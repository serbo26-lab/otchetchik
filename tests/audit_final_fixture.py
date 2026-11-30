"""Shared synthetic fixtures for the final acceptance sweep."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import Qt, QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from src.uk728 import app, db, paths, signatories
from src.uk728.reports_ui import ReportsTab
from src.uk728.ui_editors import SECTION_CONTENT


BUSY = "synthetic failure"
NAME = "Учебная запись"
WORK = "Учебная работа"
NOTES = "Учебное примечание"
DAY = "2025-12-31"
CONTENT = SECTION_CONTENT


class FinalFixture:
    """Mixin: concrete test cases supply unittest.TestCase."""
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        override = patch.object(paths, "app_dir", return_value=self.root)
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        for table in ("template_items", "templates", "work_items", "work_categories"):
            db.execute(f"DELETE FROM {table}")
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", (NAME,))
        self.house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                (self.company, NAME, 100))
        self.report = None

    def page(self, factory):
        page = factory()
        self.addCleanup(self.dispose, page)
        return page

    def dispose(self, page):
        if isinstance(page, app.MainWindow):
            for timer in (page.timer, page.context_timer, page._layout_timer,
                          page.reports_tab._autosave_timer):
                timer.stop()
            page.hide()
        else:
            if isinstance(page, ReportsTab):
                page._autosave_timer.stop()
            page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.qt.processEvents()

    def digest(self):
        return paths._logical_digest(paths.db_path())

    def select(self, page, ident):
        for index in range(page.list.count()):
            if page.list.item(index).data(Qt.UserRole) == ident:
                page.list.setCurrentRow(index)
                self.assertEqual(page.current_id, ident)
                return
        self.fail("Missing synthetic selection")

    def work(self, section=CONTENT):
        return db.execute("INSERT INTO work_items(name,category,unit,default_price) VALUES(?,?,?,?)",
                          (WORK, section, "шт.", 3))

    def category(self, parent=None):
        return db.execute("INSERT INTO work_categories(name,parent_id,section,unit) VALUES(?,?,?,?)",
                          (NAME if parent is None else WORK, parent, CONTENT, "шт."))

    def template(self):
        return db.execute("INSERT INTO templates(name,category) VALUES(?,?)", (NAME, CONTENT))

    def make_report(self):
        if self.report is None:
            self.report = db.create_report(self.company, self.house, 2025)
        return self.report

    def reports(self):
        ident = self.make_report()
        page = self.page(ReportsTab)
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.company))
        page.house_filter.setCurrentIndex(page.house_filter.findData(self.house))
        page.year_filter.setValue(2025)
        self.assertEqual(page.current_id, ident)
        return page

    def person(self, *, company=True, name=NAME):
        return signatories.save_local_signatory(
            {"full_name": name, "basis_kind": "Устав", "valid_from": "2025-01-01"},
            **({"company_id": self.company} if company else {"house_id": self.house}))
