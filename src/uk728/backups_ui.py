"""Backup and restore page; Assistant synchronization is read-only at source."""
from __future__ import annotations

from datetime import datetime
import sqlite3
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QTextEdit, QVBoxLayout,
)

from . import assistant_source, db
from .backup_restore import (
    verify_backup, pending_restore, stage_restore, cancel_restore,
    quarantine_invalid_restore_request,
)
from .paths import data_dir, make_backup
from .ui_components import ContentCard, action_panel
from .ui_editors import BaseTab, selectable_label


class BackupsTab(BaseTab):
    """Browse, verify and stage a restore; never touch a live SQLite database."""
    def __init__(self, *, main_window_type: type | None = None):
        super().__init__()
        self._main_window_type = main_window_type
        self._restore_error = ""
        self._checked_path = None
        self._check_failed = False
        layout = QVBoxLayout(self)
        assistant_card = ContentCard(
            "Общая база ГИС ЖКХ Ассистента",
            "Только чтение: УО и дома поступают из базы Ассистента. "
            "Отчёты, контакты для разъяснений и другие локальные поля "
            "сохраняются отдельно, только в базе Отчётчика."
        )
        self.assistant_path_label = selectable_label("")
        self.assistant_path_label.setObjectName("CardSubtitle")
        assistant_card.add_widget(self.assistant_path_label)
        self.assistant_summary = selectable_label("")
        assistant_card.add_widget(self.assistant_summary)
        self.assistant_choose_button = QPushButton("Выбрать базу Ассистента…")
        self.assistant_choose_button.clicked.connect(self.choose_assistant_source)
        self.assistant_sync_button = QPushButton("Обновить сведения из Ассистента")
        self.assistant_sync_button.clicked.connect(self.refresh_assistant_source)
        assistant_card.add_widget(action_panel(
            "Подключение только для чтения",
            self.assistant_choose_button, self.assistant_sync_button,
            primary=self.assistant_sync_button,
        ))
        layout.addWidget(assistant_card)
        overview = ContentCard(
            "Резервные копии базы",
            "Каждые 5 минут проверяются изменения; копия создаётся только при их наличии. "
            "Ручные копии и "
            "защитные снимки перед изменениями не удаляются автоматически."
        )
        self.archive_list = QListWidget()
        self.archive_list.setMinimumHeight(165)
        self.archive_list.setMaximumHeight(320)
        self.archive_list.currentItemChanged.connect(self._selection_changed)
        overview.add_widget(self.archive_list)
        self.empty_archive_hint = selectable_label(
            "Резервных копий пока нет. Нажмите «Создать копию», "
            "чтобы сохранить текущую базу перед проверкой или изменениями."
        )
        self.empty_archive_hint.setObjectName("CardSubtitle")
        overview.add_widget(self.empty_archive_hint)
        storage = ContentCard("Локальная папка данных")
        self.storage_path_label = selectable_label(str(data_dir()))
        storage.add_widget(self.storage_path_label)
        open_data = QPushButton("Открыть папку data")
        open_data.clicked.connect(self.show_data_path)
        storage.add_widget(action_panel("Данные программы", open_data))
        layout.addWidget(storage)
        layout.addWidget(overview)

        make = QPushButton("Создать копию")
        make.clicked.connect(self.backup_now)
        check = QPushButton("Проверить выбранную")
        check.clicked.connect(self.check_backup)
        self.check_button = check
        restore = QPushButton("Восстановить выбранную")
        restore.clicked.connect(self.restore_selected)
        self.restore_button = restore
        external = QPushButton("Выбрать файл .db…")
        external.clicked.connect(self.choose_external)
        self.external_button = external
        refresh = QPushButton("Обновить список")
        refresh.clicked.connect(self.refresh)
        overview.add_widget(action_panel(
            "Создание и проверка копий", make, check, refresh, primary=make
        ))
        overview.add_widget(action_panel(
            "Восстановление базы", restore, external, purpose="danger"
        ))
        self.pending_message = selectable_label("")
        self.pending_message.setObjectName("CardSubtitle")
        overview.add_widget(self.pending_message)
        cancel = QPushButton("Отменить подготовленное восстановление")
        cancel.clicked.connect(self.cancel_pending)
        self.cancel_button = cancel
        self.cancel_panel = action_panel("Отмена восстановления", cancel)
        overview.add_widget(self.cancel_panel)
        self.info = QTextEdit()
        self.info.setReadOnly(True)
        self.info.setMaximumHeight(125)
        layout.addWidget(self.info)
        layout.addStretch(1)
        self.refresh()

    def update_assistant_status(self, message: str = ""):
        path = assistant_source.configured_source_path()
        ready = path.is_file()
        self.assistant_path_label.setText(
            f"Источник: {path}\n"
            + ("Файл доступен. Режим подключения — только чтение." if ready
               else "Файл не найден. Укажите путь к data.db Ассистента.")
        )
        linked = db.row(
            "SELECT (SELECT COUNT(*) FROM companies WHERE assistant_source_id IS NOT NULL) AS orgs, "
            "(SELECT COUNT(*) FROM houses WHERE assistant_source_id IS NOT NULL) AS homes"
        )
        summary = (f"Связанных локальных записей: УО — {linked['orgs']}, "
                   f"домов — {linked['homes']}.")
        if message:
            summary += "\n" + message
        self.assistant_summary.setText(summary)
        self.assistant_sync_button.setEnabled(ready)
        self.assistant_sync_button.setToolTip(
            "Прочитать актуальные сведения из Ассистента." if ready else
            "Сначала выберите доступный файл базы Ассистента."
        )

    def _apply_assistant_sync(self, path: Path | None = None, *, remember: bool = False):
        win = self.window()
        is_main_window = self._main_window_type is not None and isinstance(win, self._main_window_type)
        if is_main_window and not win.save_before_assistant_sync():
            return
        try:
            # synchronize() compares source data and makes a safety copy
            # only when an actual import is necessary.
            result = assistant_source.synchronize(path, save_path=remember)
        except Exception as exc:
            QMessageBox.warning(
                self, "Сведения Ассистента не обновлены",
                f"{exc}\n\nБаза Ассистента не изменялась."
            )
            self._show_sync_status(f"Последняя попытка: ошибка чтения ({exc}).")
            return
        if is_main_window:
            try:
                win.reload_after_assistant_sync()
            except Exception as exc:
                self._show_sync_status(f"Синхронизация сохранена, но интерфейс не обновлён: {exc}")
                QMessageBox.warning(self, "Данные сохранены",
                                    f"Не удалось обновить интерфейс: {exc}. Откройте вкладку заново.")
                return
        message = (
            f"Загружено: УО — {result.organizations}, домов — {result.houses}, "
            f"подписантов — {result.signatories}. "
            f"Новых: УО — {result.new_organizations}, домов — {result.new_houses}."
        )
        if result.unchanged:
            message += " Изменений в исходных сведениях нет."
        if result.missing_area:
            message += (
                f" У {result.missing_area} домов отсутствует общая площадь "
                "помещений: нет площади к начислению и недостаточно "
                "составляющих для расчёта. Её можно указать локально."
            )
        if result.missing_management_start:
            message += (
                f" У {result.missing_management_start} домов в источнике "
                "не указана дата начала управления."
            )
        self._show_sync_status(message)
        self.msg("Данные Ассистента прочитаны. Изменена только локальная база Отчётчика.")

    def _show_sync_status(self, message):
        try:
            self.update_assistant_status(message)
        except Exception as exc:
            self.assistant_summary.setText(message + f"\nНе удалось обновить состояние подключения: {exc}")
            self.assistant_sync_button.setEnabled(False)

    def choose_assistant_source(self):
        default = assistant_source.configured_source_path()
        filename, _filter = QFileDialog.getOpenFileName(
            self, "Выберите data.db программы «ГИС ЖКХ Ассистент»",
            str(default.parent if default.parent.is_dir() else data_dir()),
            "SQLite (*.db);;Все файлы (*)"
        )
        if filename:
            self._apply_assistant_sync(Path(filename), remember=True)

    def refresh_assistant_source(self):
        self._apply_assistant_sync()

    def _selected_path(self):
        item = self.archive_list.currentItem()
        return Path(item.data(Qt.UserRole)) if item else None

    def _selection_changed(self, *_args):
        self._checked_path = None
        self._check_failed = False
        self._show_archive_context()
        self.update_controls()

    def _show_archive_context(self):
        source = self._selected_path()
        text = f"Папка данных: {data_dir()}\nРезервных копий: {self.archive_list.count()}."
        if source is not None:
            text += f"\nВыбрана копия: {source.name}. Целостность еще не проверена."
        self.info.setPlainText(text)

    def update_controls(self, *_args):
        self._restore_error = ""
        try:
            request = pending_restore()
        except ValueError as exc:
            request = None
            self._restore_error = str(exc)
        selected = self._selected_path() is not None
        pending = request is not None or bool(self._restore_error)
        self.check_button.setEnabled(selected)
        self.check_button.setToolTip("Проверить целостность выбранной копии." if selected else "Выберите копию.")
        self.restore_button.setEnabled(selected and not pending and not self._check_failed)
        self.external_button.setEnabled(not pending)
        self.cancel_button.setEnabled(pending)
        self.cancel_panel.setVisible(pending)
        self.cancel_button.setText("Отложить поврежденную заявку" if self._restore_error else
                                   "Отменить подготовленное восстановление")
        self._update_restore_hint(selected, pending)
        if self._restore_error:
            self.pending_message.setText(
                "Заявка на восстановление повреждена: " + self._restore_error +
                " Не перезапускайте программу. Отложите поврежденную заявку; "
                "ее файл и все копии будут сохранены."
            )
        elif request:
            self.pending_message.setText(
                "Восстановление подготовлено: "
                f"{request.get('selected_name', 'неизвестная копия')}. "
                "Закройте программу и откройте её снова. Текущая база будет "
                "сохранена отдельно перед восстановлением."
            )
        else:
            self.pending_message.setText(
                "Для восстановления выберите копию. После подтверждения "
                "перезапустите программу: открытая база не заменяется."
            )

    def _update_restore_hint(self, selected, pending):
        if pending:
            reason = "Сначала обработайте текущую заявку восстановления."
        elif not selected:
            reason = "Выберите резервную копию."
        elif self._check_failed:
            reason = "Копия не прошла проверку. Проверьте повторно или выберите другую."
        else:
            reason = "Проверить копию и подготовить восстановление после подтверждения."
        self.restore_button.setToolTip(reason)
        self.external_button.setToolTip(
            "Сначала обработайте текущую заявку восстановления." if pending else
            "Выбрать резервную копию вне архива."
        )

    def refresh(self):
        self._show_sync_status("")
        selected = self._selected_path()
        folder = data_dir() / "backups"
        backups = []
        unavailable = 0
        for source in folder.glob("reporting_728_*.db"):
            try:
                backups.append((source, source.stat()))
            except OSError:
                unavailable += 1
        backups.sort(key=lambda entry: entry[1].st_mtime, reverse=True)
        blocked = self.archive_list.blockSignals(True)
        try:
            self.archive_list.clear()
            for source, metadata in backups:
                stamp = datetime.fromtimestamp(metadata.st_mtime).strftime("%d.%m.%Y %H:%M")
                size = metadata.st_size / (1024 * 1024)
                item = QListWidgetItem(f"{stamp} · {size:.2f} МБ · {source.name}")
                item.setToolTip(str(source))
                item.setData(Qt.UserRole, str(source))
                self.archive_list.addItem(item)
                if selected == source:
                    self.archive_list.setCurrentItem(item)
        finally:
            self.archive_list.blockSignals(blocked)
        self.archive_list.setVisible(bool(backups))
        self.empty_archive_hint.setVisible(not backups)
        self._selection_changed()
        if unavailable:
            self.info.append(f"Недоступных копий: {unavailable}. Обновите список повторно.")

    def backup_now(self):
        try:
            path = make_backup("manual")
            if path is None:
                raise RuntimeError("Рабочая база данных ещё не создана.")
        except Exception as exc:
            QMessageBox.warning(self, "Резервная копия не создана", str(exc))
            return
        try:
            self.refresh()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Копия создана",
                                f"{path}\nНе удалось обновить список: {exc}")
            return
        for index in range(self.archive_list.count()):
            if self.archive_list.item(index).data(Qt.UserRole) == str(path):
                self.archive_list.setCurrentRow(index)
                break
        self.archive_list.setFocus()
        self.msg(f"Резервная копия создана: {path.name}")

    def check_backup(self):
        source = self._selected_path()
        if source is None:
            return
        try:
            result = verify_backup(source)
        except Exception as exc:
            self._checked_path = None
            self._check_failed = True
            self.info.setPlainText(f"Копия не прошла проверку: {source.name}\n{exc}")
            self.update_controls()
            QMessageBox.warning(self, "Копия не прошла проверку", str(exc))
            return
        self._checked_path = source
        self._check_failed = False
        self.update_controls()
        self.info.setPlainText(
            f"Копия проверена: {source.name}\n"
            f"УО: {result['companies']} · домов: {result['houses']} · "
            f"отчётов: {result['reports']} · "
            f"структура: {result['schema_version'] or 'предыдущая версия'}"
        )
        self.msg("Целостность резервной копии проверена.")

    def _confirm_restore(self, source: Path):
        try:
            result = verify_backup(source, include_digest=True)
        except Exception as exc:
            QMessageBox.warning(self, "Копия не прошла проверку", str(exc))
            return
        answer = QMessageBox.question(
            self, "Подготовить восстановление?",
            f"Файл: {source.name}\n"
            f"УО: {result['companies']}, домов: {result['houses']}, "
            f"отчётов: {result['reports']}.\n\n"
            "После следующего запуска текущая база будет заменена "
            "данными выбранной копии. Сначала программа создаст "
            "отдельную защитную копию текущей базы.\n\n"
            "Подготовить восстановление?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            stage_restore(source, expected_digest=result["logical_digest"])
        except Exception as exc:
            QMessageBox.warning(self, "Восстановление не подготовлено", str(exc))
            return
        self._refresh_restore_state()
        QMessageBox.information(
            self, "Восстановление подготовлено",
            "Закройте «Отчётность УК» и запустите программу заново. "
            "Восстановление произойдёт до открытия базы. До перезапуска "
            "его можно отменить в этом разделе."
        )

    def restore_selected(self):
        path = self._selected_path()
        if path and self.restore_button.isEnabled():
            self._confirm_restore(path)

    def choose_external(self):
        if not self.external_button.isEnabled():
            return
        filename, _selected_filter = QFileDialog.getOpenFileName(
            self, "Выберите резервную копию Отчётности УК",
            str(data_dir() / "backups"), "База SQLite (*.db);;Все файлы (*)"
        )
        if filename:
            self._confirm_restore(Path(filename))

    def cancel_pending(self):
        if self._restore_error:
            self._quarantine_invalid_request()
            return
        try:
            expected = pending_restore()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Не удалось отменить", str(exc))
            self.update_controls()
            return
        if expected is None:
            self.update_controls()
            return
        if QMessageBox.question(
            self, "Отменить восстановление?",
            "Отменить подготовленное восстановление? "
            "Текущая база останется без изменений.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            if pending_restore() != expected:
                raise ValueError("Заявка изменилась. Обновите список и повторите действие.")
            cancel_restore()
        except Exception as exc:
            QMessageBox.warning(self, "Не удалось отменить", str(exc))
            self.update_controls()
            return
        self._refresh_restore_state()
        self.msg("Восстановление отменено.")

    def _quarantine_invalid_request(self):
        if QMessageBox.question(
            self, "Отложить поврежденную заявку?",
            "Файл заявки будет сохранен под другим именем. База и резервные копии "
            "не изменятся. Отложить заявку?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            path = quarantine_invalid_restore_request()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Не удалось отложить заявку", str(exc))
            self.update_controls()
            return
        self._refresh_restore_state()
        self.msg(f"Поврежденная заявка отложена: {path.name}")

    def _refresh_restore_state(self):
        try:
            self.refresh()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.update_controls()
            QMessageBox.warning(self, "Заявка изменена",
                                f"Не удалось обновить архив: {exc}. Обновите список повторно.")

    def show_data_path(self):
        folder = data_dir()
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self.msg(f"Папка data: {folder}")
