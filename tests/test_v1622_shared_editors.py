"""The shared editor module remains independent of the application shell."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ast
from pathlib import Path
import unittest

import sqlite3
from contextlib import closing
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox, QDialogButtonBox, QTableWidgetSelectionRange
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QMouseEvent
from PySide6.QtGui import QGuiApplication

from src.uk728 import app, ui_editors
from src.uk728.ui_translation import install_dialog_translation


class SharedEditorsArchitectureTests(unittest.TestCase):
    def test_old_imports_are_the_same_objects_not_wrappers_or_duplicates(self):
        names = (
            "BaseTab", "ClickComboBox", "SafeSpinBox", "EditableComboDelegate",
            "CopyPasteTable", "numeric_error", "distinct_texts", "form_scroll",
            "selectable_label", "polish_form", "empty_record_editor",
            "restore_combo_selection", "row_get", "normalize_section",
            "work_display", "fill_combo", "set_widgets_enabled", "clear_widgets",
            "COMMON_SECTIONS", "COMMON_UNITS", "COMMON_FILL_MODES",
            "COMMON_PAYER_TYPES", "COMMON_REPAIR_BASIS",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertIs(getattr(app, name), getattr(ui_editors, name))

    def test_all_pages_continue_to_use_shared_base(self):
        for page in (
            app.CompaniesTab, app.HousesTab, app.CategoriesTab, app.WorksTab,
            app.TemplatesTab, app.ReportsTab, app.MassApplyTab, app.BackupsTab,
        ):
            self.assertTrue(issubclass(page, ui_editors.BaseTab))
        self.assertTrue(issubclass(app.MassPreviewTable, ui_editors.CopyPasteTable))

    def test_shared_module_does_not_import_application_shell(self):
        source = ast.parse(Path(ui_editors.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(source):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn("app", (node.module or "").split("."))
                self.assertNotIn("app", [alias.name for alias in node.names])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("app", alias.name.split("."))


class SharedEditorBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setQuitOnLastWindowClosed(False)

    def test_distinct_texts_retains_order_and_case_insensitive_deduplication(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE example(value TEXT)")
            conn.executemany("INSERT INTO example VALUES(?)",
                             [("alpha",), ("ALPHA",), (" beta ",), ("",), (None,)])
            with patch.object(ui_editors.db, "rows",
                              side_effect=lambda query, params=(): conn.execute(query, params).fetchall()):
                self.assertEqual(ui_editors.distinct_texts("example", "value", ["Alpha"]),
                                 ["Alpha", "beta"])

    def test_fill_combo_accepts_named_and_alternate_labels_and_preserves_selection(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE example(id INTEGER, name TEXT)")
            conn.executemany("INSERT INTO example VALUES(?,?)", [(1, "One"), (2, "Two")])
            combo = ui_editors.ClickComboBox()
            self.addCleanup(combo.close)
            with patch.object(ui_editors.db, "rows",
                              side_effect=lambda query, params=(): conn.execute(query, params).fetchall()):
                ui_editors.fill_combo(combo, "SELECT id,name FROM example ORDER BY id", empty="None")
                self.assertEqual(combo.itemText(1), "One")
                combo.setCurrentIndex(combo.findData(2))
                ui_editors.fill_combo(combo, "SELECT id,name AS label FROM example ORDER BY id DESC", empty="None")
                self.assertEqual(combo.currentData(), 2)
                self.assertEqual(combo.currentText(), "Two")
                self.assertEqual(combo.toolTip(), "Two")

    def test_copy_does_not_include_hidden_identifiers_or_filtered_rows(self):
        table = ui_editors.CopyPasteTable(2, 3)
        self.addCleanup(table.close)
        table.setColumnHidden(0, True)
        for row, values in enumerate((("77", "Visible A", "10"), ("88", "Hidden B", "20"))):
            for column, value in enumerate(values):
                table.set_value(row, column, value)
        table.selectAll()
        table.setRowHidden(1, True)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        table.copy_selection()
        self.assertEqual(clipboard.text(), "Visible A\t10")
        self.assertEqual(table.selected_visible_rows(), [0])
        table.delete_selected_rows(confirmed=True)
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.value(0, 0), "88")

    def test_copy_disjoint_ranges_does_not_silently_drop_cells(self):
        table = ui_editors.CopyPasteTable(3, 2)
        self.addCleanup(table.close)
        for row in range(3):
            table.set_value(row, 0, f"Учебная строка {row}")
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("Предыдущее содержимое")
        table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 0, 0), True)
        table.setRangeSelected(QTableWidgetSelectionRange(2, 0, 2, 0), True)
        with patch.object(QMessageBox, "warning") as warning:
            table.copy_selection()
        warning.assert_called_once()
        self.assertEqual(clipboard.text(), "Предыдущее содержимое")
        table.setRangeSelected(QTableWidgetSelectionRange(1, 0, 1, 0), True)
        table.copy_selection()
        self.assertEqual(clipboard.text(), "Учебная строка 0\nУчебная строка 1\nУчебная строка 2")

    def test_filtered_paste_targets_visible_rows_and_rejects_overflow(self):
        table = ui_editors.CopyPasteTable(3, 2)
        self.addCleanup(table.close)
        table.allow_paste_append = True
        for row, name in enumerate(("Visible A", "Hidden", "Visible B")):
            table.set_value(row, 1, name)
        table.setRowHidden(1, True)
        table.setCurrentCell(0, 1)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("Changed A\nChanged B")
        table.paste_selection()
        self.assertEqual([table.value(row, 1) for row in range(3)],
                         ["Changed A", "Hidden", "Changed B"])
        clipboard.setText("New A\nNew B\nExtra")
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual([table.value(row, 1) for row in range(3)],
                         ["Changed A", "Hidden", "Changed B"])

    def test_empty_table_paste_begins_at_first_visible_field(self):
        table = ui_editors.CopyPasteTable(0, 3)
        self.addCleanup(table.close)
        table.setColumnHidden(0, True)
        table.allow_paste_append = True
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("Synthetic work\t15")
        table.paste_selection()
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.value(0, 0), "")
        self.assertEqual(table.value(0, 1), "Synthetic work")
        self.assertEqual(table.value(0, 2), "15")

    def test_paste_keeps_hidden_and_protected_columns_and_append_policy(self):
        table = ui_editors.CopyPasteTable(1, 4)
        self.addCleanup(table.close)
        table.setColumnHidden(2, True)
        table.protected_columns = {1}
        table.set_value(0, 1, "protected")
        table.set_value(0, 2, "hidden")
        table.setCurrentCell(0, 1)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("ignored\thidden\tfirst\nignored\thidden\tsecond")
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.value(0, 1), "protected")
        self.assertEqual(table.value(0, 2), "hidden")
        self.assertEqual(table.value(0, 3), "")
        table.allow_paste_append = True
        table.context_add_handler = lambda: table.insertRow(table.rowCount())
        table.paste_selection()
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.value(1, 3), "second")
        table.setRowCount(1)
        table.context_add_handler = lambda: None
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 1)

    def test_paste_rejects_column_overflow_and_failed_row_reservation(self):
        table = ui_editors.CopyPasteTable(1, 2)
        self.addCleanup(table.close)
        table.allow_paste_append = True
        table.set_value(0, 0, "Original")
        table.setCurrentCell(0, 0)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("A\tB\tC")
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.value(0, 0), "Original")
        table.context_add_handler = lambda: table.insertRow(1) if table.rowCount() == 1 else None
        clipboard.setText("A\nB\nC")
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.value(0, 0), "Original")


    def test_paste_preserves_item_metadata_and_readonly_flags(self):
        table = ui_editors.CopyPasteTable(1, 3)
        self.addCleanup(table.close)
        for col, value in enumerate(("Original", "Read only", "Original last")):
            table.set_value(0, col, value)
        editable = table.item(0, 0)
        editable.setData(Qt.UserRole, {"source": "synthetic", "id": 42})
        editable.setTextAlignment(Qt.AlignRight)
        protected = table.item(0, 1)
        protected.setFlags(protected.flags() & ~Qt.ItemIsEditable)
        original_flags = protected.flags()
        table.setCurrentCell(0, 0)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("Updated\tAttempted overwrite\tUpdated last")
        table.paste_selection()
        self.assertIs(table.item(0, 0), editable)
        self.assertEqual(editable.text(), "Updated")
        self.assertEqual(editable.data(Qt.UserRole), {"source": "synthetic", "id": 42})
        self.assertEqual(editable.textAlignment(), int(Qt.AlignRight))
        self.assertEqual(protected.text(), "Read only")
        self.assertEqual(protected.flags(), original_flags)
        self.assertEqual(table.value(0, 2), "Updated last")


class SharedInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def test_standard_buttons_are_russian_and_translation_is_idempotent(self):
        install_dialog_translation(self.qt)
        translator = self.qt._reporter_dialog_translator
        install_dialog_translation(self.qt)
        self.assertIs(self.qt._reporter_dialog_translator, translator)
        box = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.addCleanup(box.close)
        self.assertEqual(box.button(QDialogButtonBox.Save).text().replace("&", ""), "Сохранить")
        self.assertEqual(box.button(QDialogButtonBox.Cancel).text().replace("&", ""), "Отмена")
        message = QMessageBox()
        self.addCleanup(message.close)
        message.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        self.assertEqual(message.button(QMessageBox.Yes).text().replace("&", ""), "Да")
        self.assertEqual(message.button(QMessageBox.No).text().replace("&", ""), "Нет")
        self.assertIsNone(translator.translate("OtherContext", "Save"))

    def test_table_modifier_click_preserves_selection_without_opening_editor(self):
        table = ui_editors.CopyPasteTable(3, 1)
        self.addCleanup(table.close)
        table.setItemDelegateForColumn(0, ui_editors.EditableComboDelegate(lambda: ["A", "B"], table))
        for row in range(3):
            table.set_value(row, 0, f"Учебная строка {row}")
        table.show()
        self.qt.processEvents()
        table.setCurrentCell(0, 0)

        def click(row, modifiers):
            point = table.visualItemRect(table.item(row, 0)).center()
            QTest.mouseClick(table.viewport(), Qt.LeftButton, modifiers, point)

        with patch("src.uk728.ui_editors.QTimer.singleShot") as schedule:
            click(2, Qt.ControlModifier)
            self.assertEqual(table.selected_visible_rows(), [2, 0])
            schedule.assert_not_called()
            click(0, Qt.NoModifier)
            schedule.reset_mock()
            click(2, Qt.ShiftModifier)
            self.assertEqual(table.selected_visible_rows(), [2, 1, 0])
            schedule.assert_not_called()
            click(1, Qt.NoModifier)
            schedule.assert_called_once()

    def test_editable_combo_right_click_does_not_schedule_popup(self):
        combo = ui_editors.ClickComboBox()
        self.addCleanup(combo.close)
        combo.setEditable(True)
        edit = combo.lineEdit()
        right = QMouseEvent(QEvent.MouseButtonPress, QPointF(4, 4), QPointF(4, 4),
                            Qt.RightButton, Qt.RightButton, Qt.NoModifier)
        left = QMouseEvent(QEvent.MouseButtonPress, QPointF(4, 4), QPointF(4, 4),
                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        with patch("src.uk728.ui_editors.QTimer.singleShot") as schedule:
            combo.eventFilter(edit, right)
            schedule.assert_not_called()
            combo.eventFilter(edit, left)
            schedule.assert_called_once()


if __name__ == "__main__":
    unittest.main()
