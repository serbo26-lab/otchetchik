"""Exercise previously unmeasured UI handlers with synthetic local records."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import Qt, QPoint, QCoreApplication, QEvent
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMenu, QMessageBox, QStyleOptionViewItem

from src.uk728 import db, paths, assistant_source
from src.uk728.app import MainWindow
from src.uk728.backups_ui import BackupsTab
from src.uk728.mass_apply_ui import MassPreviewTable
from src.uk728.reports_ui import AddFromReferenceDialog, ReportSigningDialog
from src.uk728.signatories import SignatoryListDialog
from src.uk728.ui_editors import ClickComboBox, CopyPasteTable, EditableComboDelegate
from test_v1614_assistant_source import source_fixture


class RemainingUIAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        override = patch.object(paths, "app_dir", return_value=self.root)
        override.start()
        self.addCleanup(override.stop)
        db.init_db()

    def dispose_widget(self, widget):
        # Closing a Qt widget only hides it; native popup/style objects can
        # outlive the Python test. Drain deferred deletion before re-theming
        # the QApplication in the next test.
        if isinstance(widget, ClickComboBox):
            widget.hidePopup()
        widget.close()
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_backup_source_picker_cancel_connect_and_refresh(self):
        page = BackupsTab()
        self.addCleanup(self.dispose_widget, page)
        source = self.root / "synthetic.db"
        source_fixture(source)
        before = paths._logical_digest(paths.db_path())
        with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")):
            page.choose_assistant_source()
        self.assertEqual(paths._logical_digest(paths.db_path()), before)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(source), "")):
            page.choose_assistant_source()
        self.assertEqual(assistant_source.configured_source_path(), source)
        with sqlite3.connect(source) as connection:
            connection.execute("UPDATE management_organizations SET name='Учебная новая УО'")
        page.assistant_sync_button.click()
        self.assertEqual(db.row("SELECT name FROM companies")[0], "Учебная новая УО")
        self.assertTrue(page.assistant_sync_button.isEnabled())

    def test_external_backup_picker_and_data_folder(self):
        page = BackupsTab()
        self.addCleanup(self.dispose_widget, page)
        backup = paths.make_backup("manual")
        with patch.object(page, "_confirm_restore") as confirm:
            with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")):
                page.choose_external()
            confirm.assert_not_called()
            with patch.object(QFileDialog, "getOpenFileName", return_value=(str(backup), "")):
                page.choose_external()
            confirm.assert_called_once_with(backup)
        with patch("src.uk728.backups_ui.QDesktopServices.openUrl", return_value=False) as open_url, \
             patch.object(page, "msg") as message:
            page.show_data_path()
            self.assertEqual(open_url.call_args.args[0].toLocalFile(), str(paths.data_dir()).replace("\\", "/"))
            self.assertIn(str(paths.data_dir()), message.call_args.args[0])

    def test_archive_refresh_skips_unavailable_file_and_recovers(self):
        first = paths.make_backup("manual")
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        second = paths.make_backup("manual")
        page = BackupsTab()
        self.addCleanup(self.dispose_widget, page)
        self.assertEqual(page.archive_list.count(), 2)
        original_stat = Path.stat

        def stat_or_fail(path, *args, **kwargs):
            if path == first:
                raise FileNotFoundError("synthetic unavailable archive")
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", new=stat_or_fail):
            page.refresh()
        self.assertEqual(page.archive_list.count(), 1)
        self.assertEqual(page.archive_list.item(0).data(Qt.UserRole), str(second))
        self.assertIn("Недоступных копий: 1", page.info.toPlainText())
        self.assertFalse(page.archive_list.signalsBlocked())
        page.refresh()
        self.assertEqual(page.archive_list.count(), 2)
        self.assertNotIn("Недоступных копий", page.info.toPlainText())

    def test_backup_and_restore_failures_keep_archive_and_current_database(self):
        backup = paths.make_backup("manual")
        page = BackupsTab()
        self.addCleanup(self.dispose_widget, page)
        before = paths._logical_digest(paths.db_path())
        with patch("src.uk728.backups_ui.make_backup", side_effect=OSError("synthetic disk full")), \
             patch.object(QMessageBox, "warning") as warning:
            page.backup_now()
        warning.assert_called_once()
        self.assertIn("synthetic disk full", warning.call_args.args[2])
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            page._confirm_restore(backup)
        self.assertFalse((paths.data_dir() / ".restore_request.json").exists())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch("src.uk728.backups_ui.stage_restore", side_effect=OSError("synthetic restore failure")), \
             patch.object(QMessageBox, "warning") as warning:
            page._confirm_restore(backup)
        warning.assert_called_once()
        self.assertIn("synthetic restore failure", warning.call_args.args[2])
        self.assertEqual(paths._logical_digest(paths.db_path()), before)
        self.assertTrue(backup.is_file())
        self.assertFalse((paths.data_dir() / ".restore_request.json").exists())

    def test_table_keyboard_copy_paste_and_delegate_commit(self):
        table = CopyPasteTable(2, 2)
        self.addCleanup(self.dispose_widget, table)
        table.set_value(0, 0, "Учебная строка")
        table.set_value(0, 1, "шт.")
        table.setCurrentCell(0, 0)
        table.show()
        table.setFocus()
        QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier)
        self.assertEqual(QGuiApplication.clipboard().text(), "Учебная строка")
        table.setCurrentCell(1, 0)
        QTest.keyClick(table, Qt.Key_V, Qt.ControlModifier)
        self.assertEqual(table.value(1, 0), "Учебная строка")
        delegate = EditableComboDelegate(lambda: ["шт.", "м²"], table)
        model = table.model()
        index = model.index(0, 1)
        editor = delegate.createEditor(table, QStyleOptionViewItem(), index)
        delegate.setEditorData(editor, index)
        self.assertEqual(editor.currentText(), "шт.")
        editor.setCurrentText("Учебная единица")
        delegate.setModelData(editor, model, index)
        self.assertEqual(table.value(0, 1), "Учебная единица")
        self.app.processEvents()
        editor.hidePopup()
        editor.close()

    def test_context_menus_preserve_readonly_preview(self):
        normal = CopyPasteTable(1, 1)
        preview = MassPreviewTable(1, 1)
        self.addCleanup(self.dispose_widget, normal)
        self.addCleanup(self.dispose_widget, preview)
        normal.set_value(0, 0, "Учебная строка")
        normal.setCurrentCell(0, 0)
        preview.set_value(0, 0, "Учебный предпросмотр")
        seen = []

        class RecordingMenu(QMenu):
            def exec(self, *_args):
                seen.append([action.text() for action in self.actions()])
                return None

        # Replace the constructor at the Python call site. Patching the
        # overloaded native QMenu.exec on the Qt class did not intercept
        # the blocking call on Windows.
        with patch("src.uk728.ui_editors.QMenu", RecordingMenu), \
             patch("src.uk728.mass_apply_ui.QMenu", RecordingMenu):
            normal._menu(QPoint(1, 1))
            preview._menu(QPoint(1, 1))
        self.assertIn("Вставить", seen[0])
        self.assertEqual(seen[1], ["Копировать выделенное"])

    def test_page_commands_and_signatory_dialog_context(self):
        company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        house = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                           (company, "Учебный дом"))
        report = db.create_report(company, house, 2025)
        window = MainWindow()
        self.addCleanup(self.dispose_widget, window)
        window.show()
        self.app.processEvents()
        self.assertIn("Санитарное содержание", window.works_tab.category_names())
        self.assertIn("Дератизация", window.works_tab.subcategory_names())
        window.page_header.guide_button.click()
        self.assertFalse(window.page_header.guide.isHidden())
        window.page_header.guide_button.click()
        self.assertTrue(window.page_header.guide.isHidden())
        self.assertEqual(window.company_tab.current_id, company)
        with patch.object(SignatoryListDialog, "exec", return_value=QDialog.Rejected) as execute:
            window.company_tab.open_signatories()
            window.houses_tab.reload()
            self.assertEqual(window.houses_tab.current_id, house)
            window.houses_tab.open_org_signatories()
            window.houses_tab.open_house_signatories()
            self.assertEqual(execute.call_count, 3)
        page = window.reports_tab
        page.reload_filters()
        page.company_filter.setCurrentIndex(page.company_filter.findData(company))
        page.house_filter.setCurrentIndex(page.house_filter.findData(house))
        page.year_filter.setValue(2025)
        page.refresh()
        self.assertEqual(page.current_id, report)
        page.fill_full_year()
        with patch.object(ReportSigningDialog, "exec", return_value=QDialog.Rejected) as execute:
            page._open_signing()
            execute.assert_called_once()
        for section, table in (("Содержание", page.content_table),
                               ("Текущий ремонт", page.repair_table),
                               ("Управление", page.management_table)):
            with self.subTest(section=section):
                work = db.row("SELECT id FROM work_items WHERE category=? ORDER BY id", (section,))[0]

                def accept(dialog):
                    dialog.selected_id = work
                    return QDialog.Accepted

                with patch.object(AddFromReferenceDialog, "exec", new=accept):
                    page.add_from_reference(section)
                self.assertEqual(table.rowCount(), 1)
        page.flush_autosave()
        bundle = db.load_report_bundle(report)
        self.assertEqual([len(bundle[key]) for key in ("content", "repair", "management")], [1, 1, 1])

    def test_window_destroyed_before_layout_timer_does_not_run_callback(self):
        window = MainWindow()
        self.assertTrue(window._layout_timer.isActive())
        from scripts.run_ui_tests import capture_unhandled_exceptions
        with capture_unhandled_exceptions() as errors:
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
            QTest.qWait(50)
        self.assertEqual(errors, [])

    def test_context_refresh_survives_sqlite_exception(self):
        window = MainWindow()
        self.addCleanup(self.dispose_widget, window)
        with patch.object(window, "_refresh_sidebar_company", side_effect=sqlite3.OperationalError("synthetic lock")):
            window.refresh_context()
        self.assertIn("недоступен", window.page_header.context.text())
        self.assertIn("synthetic lock", window.statusBar().currentMessage())
        window.refresh_context()
        self.assertNotIn("недоступен", window.page_header.context.text())


    def test_combobox_mouse_click_opens_list_and_preserves_choice(self):
        combo = ClickComboBox()
        self.addCleanup(self.dispose_widget, combo)
        combo.addItems(["Учебный вариант А", "Учебный вариант Б"])
        combo.resize(260, 35)
        combo.show()
        self.app.processEvents()
        QTest.mouseClick(combo, Qt.LeftButton, pos=QPoint(20, 15))
        self.app.processEvents()
        self.assertTrue(combo.view().isVisible())
        combo.hidePopup()
        self.assertEqual(combo.currentIndex(), 0)
        combo.setCurrentIndex(1)
        QTest.mouseClick(combo, Qt.RightButton, pos=QPoint(20, 15))
        self.app.processEvents()
        self.assertFalse(combo.view().isVisible())
        self.assertEqual(combo.currentIndex(), 1)


if __name__ == "__main__":
    unittest.main()
