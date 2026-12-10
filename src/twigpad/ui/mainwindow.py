# SPDX-License-Identifier: GPL-3.0-or-later
"""Main window: note tree on the left, article editor on the right."""
from __future__ import annotations

import contextlib
import os
import shutil
import zipfile
from typing import List, Optional

from PyQt5.QtCore import (
    QDateTime, QEvent, QFileSystemWatcher, QLocale, QMimeData, QProcess, QProcessEnvironment, QSettings, QSize, Qt,
    QTimer, QUrl,
)
from PyQt5.QtGui import (
    QColor, QDesktopServices, QPalette, QFont, QIcon, QKeySequence, QPixmap, QTextBlockFormat,
    QTextCharFormat, QTextCursor, QTextLength, QTextListFormat, QTextTableFormat,
)
from PyQt5.QtWidgets import (
    QAbstractItemView, QAction, QActionGroup, QApplication, QColorDialog, QDialog,
    QDialogButtonBox, QFileDialog, QFontDialog, QFormLayout, QLabel, QLineEdit,
    QMainWindow, QMenu, QSplitter, QStyle, QSystemTrayIcon, QTabBar, QTextEdit,
    QToolButton, QVBoxLayout, QWidget,
)

from .. import (
    APP_ID, APP_NAME, __version__, desktop, developer, export, hjt, importers, links, portable, recovery, search, spell,
    tags, textfmt, twig,
)
from ..model import Document, Node
from . import fonts, icons, iconset, popups, printing, theme, treestyle, treeundo
from .editor import ArticleEdit, heading_format
from .finddialog import FindDialog
from .treesearch import TreeSearchDialog
from .highlighter import ArticleHighlighter
from .panels import BacklinksPanel, TagsPanel
from .tree import NoteItem, NoteTree, short
from .. import i18n
from ..i18n import N_, ntr, tr

def _filters(*pairs: tuple) -> str:
    """File dialog filters: (name, patterns) pairs, the names translated."""
    return ";;".join(f"{tr(name)} ({patterns})" for name, patterns in pairs)


ALL_FILES = (N_("All files"), "*")


def file_filters() -> str:
    return _filters((N_("Notes files and backups"), "*.twig *.hjt *.HJT *.bak *.BAK *.hjt~ *.zip"),
                    (N_("Twigpad notes"), "*.twig"), (N_("Tree notes"), "*.hjt *.HJT"), ALL_FILES)


def twig_filter() -> str:
    return _filters((N_("Twigpad notes"), "*.twig"))


def hjt_filter() -> str:
    return _filters((N_("Tree notes"), "*.hjt"))


def image_filters() -> str:
    return _filters((N_("Images"), "*.png *.jpg *.jpeg *.gif *.bmp *.webp"), ALL_FILES)


def text_filters() -> str:
    return _filters((N_("Text files"), "*.txt *.text *.md *.log"), ALL_FILES)


OWN_EXTS = (".hjt", ".twig")
VIEW_MODES = ("both", "tree", "article")
STARTUP_MODES = {"reopen": N_("&Reopen the Last File"), "ask": N_("&Ask Whether to Reopen the Last File"),
                 "quickstart": N_("Show the &Quick Start Window"), "new": N_("Start With a &New File")}
CLOSE_MODES = {"ask": N_("&Ask Whether to Save"), "save": N_("&Save Automatically"),
               "discard": N_("&Don't Save (not recommended)")}
COLOR_KEYS = ("tree_bg", "tree_fg", "article_bg", "article_fg")
TOOLBAR_ICON_SIZES = {N_("&Small"): 16, N_("&Medium"): 20, N_("&Large"): 24, N_("&Extra Large"): 32}
DEFAULT_TOOLBAR_ICON_SIZE = 24
TOOLBAR_LABELS = {"icons": (N_("&Icons Only"), Qt.ToolButtonIconOnly),
                  "beside": (N_("Text &Beside Icons"), Qt.ToolButtonTextBesideIcon),
                  "under": (N_("Text &Under Icons"), Qt.ToolButtonTextUnderIcon)}
TREE_ICON_SIZES = TOOLBAR_ICON_SIZES
ZOOM_RANGE = (-6, 24)   # points added to the chosen font size
NEW_FILE_TITLE = "Notes"
NODE_MIME = "application/x-twigpad-notes"
MAX_RECENT = 10
AUTOSAVE_MINUTES = 5
DEFAULT_MARKER = "#ffeb3b"   # Highlight's colour until another is picked


def _and_list(words: List[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    if len(words) == 1:
        return words[0]
    return tr("{items} and {last}").format(items=", ".join(words[:-1]), last=words[-1])


class MainWindow(QMainWindow):
    def __init__(self, settings: Optional[QSettings] = None):
        self._recovery_id = recovery.new_id()   # this window's crash-recovery copy
        self._recovery_dirty = False              # changed since the last copy was written
        self._copy_dirty = False                  # changed since the last "-copy" backup was written
        super().__init__()
        self.settings = settings or QSettings(APP_ID, APP_ID)
        self.path: Optional[str] = None       # where Save writes; None = ask
        self.source_name = ""                 # name shown when path is None
        self.encoding = "cp1252"
        self._loading = False
        self._editing_item: Optional[NoteItem] = None
        self._editor_dirty = False
        self._backed_up_path: Optional[str] = None
        self._find_dialog: Optional[FindDialog] = None
        self._tree_search: Optional[TreeSearchDialog] = None
        self.read_only = False
        self.view_mode = "both"
        self._tray: Optional[QSystemTrayIcon] = None
        self._last_auto_paste = ""
        self._views: List[dict] = []          # one per tab: {"root": item|None, "current": item|None}
        self._disk_stamp = None               # (mtime, size) of the open file as we last saw it
        self._checking_disk = False
        self.speller: Optional[spell.Speller] = None
        self.crypto: Optional[twig.KeyInfo] = None   # set when the file is password protected
        self._plain_ok_path: Optional[str] = None    # .hjt the user chose to save without formatting

        self.tree = NoteTree()
        self.tabs = QTabBar()
        self.tabs.setDocumentMode(True)
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setExpanding(False)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setVisible(False)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.tabMoved.connect(self._on_tab_moved)
        self.tree_pane = QWidget()
        lay = QVBoxLayout(self.tree_pane)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.tabs)
        lay.addWidget(self.tree)

        self.editor = ArticleEdit()
        self.editor.needRich.connect(self.make_rich)
        self.link_highlighter = ArticleHighlighter(self.editor.document())
        self.editor.viewport().installEventFilter(self)  # Ctrl+click follows links
        self.editor.installEventFilter(self)             # Tab switches panes (option)
        self.editor.setContextMenuPolicy(Qt.CustomContextMenu)
        self.editor.customContextMenuRequested.connect(self._editor_menu)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self.tree_pane)
        self.splitter.addWidget(self.editor)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setSizes([260, 740])
        self.setCentralWidget(self.splitter)

        self.autosave_timer = QTimer(self)
        self.autosave_timer.setInterval(AUTOSAVE_MINUTES * 60 * 1000)
        self.autosave_timer.timeout.connect(self.autosave)
        self.info_timer = QTimer(self)        # backlinks, tags and word count, after a pause
        self.info_timer.setSingleShot(True)
        self.info_timer.setInterval(250)
        self.info_timer.timeout.connect(self.refresh_info)
        self.recovery_timer = QTimer(self)    # crash-recovery copy of unsaved changes
        self.recovery_timer.setInterval(recovery.INTERVAL_MS)
        self.recovery_timer.timeout.connect(self.write_recovery)
        self.recovery_timer.start()
        self.watcher = QFileSystemWatcher(self)
        self.disk_timer = QTimer(self)
        self.disk_timer.setSingleShot(True)
        self.disk_timer.setInterval(400)
        self.disk_timer.timeout.connect(self.check_disk)
        self.watcher.fileChanged.connect(self._on_file_changed)

        self.backlinks_panel = BacklinksPanel(self)
        self.tags_panel = TagsPanel(self)
        for panel in (self.backlinks_panel, self.tags_panel):
            self.addDockWidget(Qt.RightDockWidgetArea, panel)
            panel.noteActivated.connect(self.go_to_note)
            panel.visibilityChanged.connect(self._on_panel_visibility)
            panel.hide()

        self._create_actions()
        self._create_menus()
        for a in self.menuBar().actions():
            if a.menu() is not None:
                self._fit_menus(a.menu())
        self._create_toolbar()
        self._create_statusbar()

        self.tree.currentItemChanged.connect(self._on_current_changed)
        self.tree.itemChanged.connect(self._on_item_renamed)
        self.tree.structureChanged.connect(self._on_structure_changed)
        self.editor.textChanged.connect(self._on_text_changed)
        self.editor.cursorPositionChanged.connect(self._update_cursor_label)
        self.editor.selectionChanged.connect(self._update_word_label)
        self.editor.undoAvailable.connect(self._update_undo_actions)
        self.editor.redoAvailable.connect(self._update_undo_actions)
        QApplication.instance().focusChanged.connect(self._on_focus_changed)
        QApplication.clipboard().dataChanged.connect(self._on_clipboard_changed)

        self.tree_history = treeundo.History()
        self._tree_recording = False
        self._last_pane = "tree"
        self.tree.recorder = self.tree_change
        self._restore_settings()
        self._load_speller()
        self.new_file(confirm=False)

    # ================================================================ setup

    def _action(self, text, slot, shortcut=None, icon=None, tip=None,
                context_widget=None, checkable=False) -> QAction:
        act = QAction(text, self)
        if icon is not None:
            act.setIcon(icon)
        if isinstance(shortcut, (list, tuple)):
            act.setShortcuts([QKeySequence(k) for k in shortcut])
        elif shortcut:
            act.setShortcut(QKeySequence(shortcut))
        if tip:
            act.setStatusTip(tip)
            act.setToolTip(tip)
        if checkable:
            act.setCheckable(True)
            act.toggled.connect(slot)
        else:
            act.triggered.connect(lambda _checked=False: slot())
        if context_widget is not None:
            # Shortcut only works while that pane has the keyboard focus, so
            # e.g. Del deletes a node in the tree but a character in the editor.
            act.setShortcutContext(Qt.WidgetShortcut)
            context_widget.addAction(act)
        return act

    def _create_actions(self) -> None:
        S = QStyle
        t, e = self.tree, self.editor

        # File
        self.act_new = self._action(tr("&New"), self.new_file, QKeySequence.New,
                                    icons.themed("document-new", S.SP_FileIcon), tr("Start a new file"))
        self.act_open = self._action(tr("&Open..."), self.open_file, QKeySequence.Open,
                                     icons.themed("document-open", S.SP_DialogOpenButton),
                                     tr("Open a tree notes file or a backup"))
        self.act_save = self._action(tr("&Save"), self.save, QKeySequence.Save,
                                     icons.themed("document-save", S.SP_DialogSaveButton), tr("Save the file"))
        self.act_save_as = self._action(tr("Save &As..."), self.save_as, "Ctrl+Alt+S",
                                        tip=tr("Save under a new name"))
        self.act_import_tree = self._action(
            tr("Tree File or Backup (into the selected node)..."), self.import_tree_file,
            tip=tr("Add all nodes of another tree file or backup inside the selected node"))
        self.act_make_backup = self._action(
            tr("&Back Up Notes and Settings..."), lambda: self.make_backup(),
            tip=tr("Put your notes files and settings in one .zip file, to move to a new computer"))
        self.act_restore_backup = self._action(
            tr("&Restore from Backup..."), lambda: self.restore_backup(),
            tip=tr("Bring back notes files and settings from a backup; files already here are left alone"))
        self.act_import_text = self._action(tr("Text Files as New Nodes..."), self.import_text_files,
                                            tip=tr("Add one or more text files as new nodes inside the selected node"))
        self.act_replace_article = self._action(
            tr("Text File into Article (Replace Its Text)..."), self.replace_article_from_file,
            tip=tr("Replace the text of the selected node with a text file"))
        self.act_import_csv = self._action(tr("CSV File (one node per row)..."), self.import_csv_file,
                                           tip=tr("Add a node for every row of a CSV file inside the selected node"))
        self.act_export_node = self._action(tr("Selected Node..."), lambda: self.export_file("text", "node"))
        self.act_export_branch = self._action(tr("Selected Node and Subnodes..."),
                                              lambda: self.export_file("text", "branch"))
        self.act_export_all = self._action(tr("Whole File..."), lambda: self.export_file("text", "all"))
        self.act_html_node = self._action(tr("Selected Node..."), lambda: self.export_file("html", "node"))
        self.act_html_branch = self._action(tr("Selected Node and Subnodes..."),
                                            lambda: self.export_file("html", "branch"))
        self.act_html_all = self._action(tr("Whole File..."), lambda: self.export_file("html", "all"))
        self.act_export_tree = self._action(
            tr("Selected Node and Subnodes as Tree File (.hjt)..."), lambda: self.export_file("hjt", "branch"),
            tip=tr("Save the selected branch as a separate tree notes file"))
        self.act_print = self._action(tr("&Print..."), lambda: self.print_nodes("branch"), QKeySequence.Print,
                                      icons.themed("document-print", S.SP_FileDialogDetailedView),
                                      tr("Print the selected node and its subnodes"))
        self.act_print_node = self._action(tr("Print Selected Node &Only..."), lambda: self.print_nodes("node"))
        self.act_print_all = self._action(tr("Print &Whole File..."), lambda: self.print_nodes("all"))
        self.act_read_only = self._action(tr("Read &Only"), self.set_read_only, checkable=True,
                                          tip=tr("Protect the open file from changes"))
        self.act_set_password = self._action(tr("Set &Password..."), self.set_password,
                                             tip=tr("Encrypt the file with a password (saved as .twig)"))
        self.act_remove_password = self._action(tr("Remo&ve Password"), self.remove_password,
                                                tip=tr("Save the file without a password from now on"))
        self.act_tray = self._action(tr("&Minimize to Tray"), self.minimize_to_tray, "Ctrl+M",
                                     tip=tr("Hide the window; click the tray icon to bring it back"))
        self.act_exit = self._action(tr("E&xit"), self.close, "Ctrl+Q")

        # Edit. Undo and Redo work on the article's text in the article, and
        # on the tree (add, delete, move, sort, paste, rename...) in the tree.
        self.act_undo = self._action(tr("&Undo"), self.undo, QKeySequence.Undo,
                                     icons.themed("edit-undo", S.SP_ArrowBack), context_widget=e)
        self.act_redo = self._action(tr("&Redo"), self.redo, ["Ctrl+Y", "Ctrl+Shift+Z"],
                                     icons.themed("edit-redo", S.SP_ArrowForward), context_widget=e)
        self.act_tree_undo = self._action(tr("Undo Tree Change"), self.undo_tree, QKeySequence.Undo,
                                          context_widget=t)
        self.act_tree_redo = self._action(tr("Redo Tree Change"), self.redo_tree, ["Ctrl+Y", "Ctrl+Shift+Z"],
                                          context_widget=t)
        self.act_cut = self._action(tr("Cu&t"), self.cut_article, QKeySequence.Cut, context_widget=e,
                                    tip=tr("Cut the selected text, or the whole article when nothing is selected"))
        self.act_copy = self._action(tr("&Copy"), self.copy_article, QKeySequence.Copy, context_widget=e,
                                     tip=tr("Copy the selected text, or the whole article when nothing is selected"))
        self.act_delete_text = self._action(tr("De&lete"), self.delete_article_text,
                                            tip=tr("Delete the selected text, or the whole article (asks first)"))
        self.act_goto_start = self._action(tr("Go to &Start"), lambda: self._goto(QTextCursor.Start))
        self.act_goto_end = self._action(tr("Go to &End"), lambda: self._goto(QTextCursor.End))
        self.act_paste = self._action(tr("&Paste"), e.paste, QKeySequence.Paste, context_widget=e)
        self.act_paste_plain = self._action(tr("Paste a&s Plain Text"), self.paste_plain, "Ctrl+Shift+V",
                                            tip=tr("Paste the copied text without its formatting"),
                                            context_widget=e)
        self.act_select_all = self._action(tr("Select &All"), e.selectAll, QKeySequence.SelectAll,
                                           context_widget=e)
        for a, name in ((self.act_undo, tr("Undo")), (self.act_redo, tr("Redo")),
                        (self.act_tree_undo, tr("Undo a Tree Change")), (self.act_tree_redo, tr("Redo a Tree Change"))):
            a.setEnabled(False)
            a.setProperty("shortcut_name", name)   # the menu text changes ("Undo Delete ...")
        self.act_date = self._action(tr("Insert &Date"), lambda: self.insert_datetime("date"),
                                     "Ctrl+Shift+D", context_widget=e)
        self.act_time = self._action(tr("Insert &Time"), lambda: self.insert_datetime("time"),
                                     "Ctrl+Shift+T", context_widget=e)
        self.act_datetime = self._action(tr("Insert Date &and Time"), lambda: self.insert_datetime("both"),
                                         "F5", context_widget=e)
        self.act_follow_link = self._action(tr("&Follow Link"), self.follow_link, "Ctrl+H",
                                            tip=tr("Open the link at the cursor (Ctrl+click also works)"),
                                            context_widget=e)
        self.act_link_file = self._action(tr("Link to &File..."), lambda: self.insert_file_link(False),
                                          tip=tr("Insert a link to a file"))
        self.act_link_folder = self._action(tr("Link to F&older..."), lambda: self.insert_file_link(True),
                                            tip=tr("Insert a link to a folder"))
        self.act_insert_file = self._action(tr("Text from F&ile..."), self.insert_text_file,
                                            tip=tr("Insert the contents of a text file at the cursor"))
        self.act_word_count = self._action(tr("&Word Count..."), self.show_word_count,
                                           tip=tr("Count words in the selection, article, branch and file"))

        # Format: formatted text (turns a plain note into a formatted one)
        def rich(text, slot, key=None, tip=None, checkable=False):
            return self._action(text, slot, key, tip=tip, context_widget=e if key else None,
                                checkable=checkable)
        self.act_bold = rich(tr("&Bold"), lambda: self.toggle_char("bold"), "Ctrl+B")
        self.act_italic = rich(tr("&Italic"), lambda: self.toggle_char("italic"), "Ctrl+I")
        self.act_underline = rich(tr("U&nderline"), lambda: self.toggle_char("underline"), "Ctrl+U")
        self.act_strike = rich(tr("Stri&kethrough"), lambda: self.toggle_char("strike"))
        self.act_text_color = rich(tr("Text &Colour..."), lambda: self.choose_color(False))
        self.act_highlight = rich(tr("&Highlight Colour..."), lambda: self.choose_color(True))
        self.act_mark = rich(tr("Highlight"), self.highlight_selection,
                             tip=tr("Highlight the selected text like a marker pen, in the last highlight colour"))
        self.act_unmark = rich(tr("Remove Highlight"), self.remove_highlight,
                               tip=tr("Remove the highlight from the selected text"))
        self.act_char_font = rich(tr("&Font..."), self.choose_char_font)
        self.act_bigger = rich(tr("Larger Text"), lambda: self.change_size(2), "Ctrl+Shift+.")
        self.act_smaller = rich(tr("Smaller Text"), lambda: self.change_size(-2), "Ctrl+Shift+,")
        self.act_styles = {}
        for level, label in ((0, tr("Normal Text")), (1, tr("Heading 1")), (2, tr("Heading 2")), (3, tr("Heading 3"))):
            self.act_styles[level] = rich(label, lambda lv=level: self.set_heading(lv),
                                          f"Ctrl+{level}")
        self.act_bullets = rich(tr("&Bulleted List"), lambda: self.toggle_list(QTextListFormat.ListDisc))
        self.act_numbers = rich(tr("&Numbered List"), lambda: self.toggle_list(QTextListFormat.ListDecimal))
        self.act_align = {}
        for name, flag, label in (("left", Qt.AlignLeft, tr("Align &Left")), ("center", Qt.AlignHCenter, tr("&Centre")),
                                  ("right", Qt.AlignRight, tr("Align &Right"))):
            self.act_align[name] = rich(label, lambda f=flag: self.set_alignment(f))
        self.act_image = rich(tr("&Picture..."), self.insert_image_file,
                              tip=tr("Insert a picture into the article"))
        self.act_table = rich(tr("&Table..."), self.insert_table, tip=tr("Insert a table"))
        self.act_row = rich(tr("Insert &Row Below"), lambda: self.table_edit("row"))
        self.act_col = rich(tr("Insert &Column Right"), lambda: self.table_edit("col"))
        self.act_del_row = rich(tr("&Delete Row"), lambda: self.table_edit("del-row"))
        self.act_del_col = rich(tr("D&elete Column"), lambda: self.table_edit("del-col"))
        self.act_hr = rich(tr("&Horizontal Line"), self.insert_rule)
        self.act_clear_fmt = rich(tr("Clear Formatting"), self.clear_formatting,
                                  tip=tr("Remove the formatting of the selected text"))
        self.act_plain = rich(tr("Convert Note to &Plain Text..."), self.make_plain,
                              tip=tr("Remove all formatting and pictures from this note"))
        self.rich_actions = [self.act_bold, self.act_italic, self.act_underline, self.act_strike,
                             self.act_text_color, self.act_highlight, self.act_mark, self.act_unmark,
                             self.act_char_font, self.act_bigger,
                             self.act_smaller, *self.act_styles.values(), self.act_bullets,
                             self.act_numbers, *self.act_align.values(), self.act_image, self.act_table,
                             self.act_row, self.act_col, self.act_del_row, self.act_del_col, self.act_hr,
                             self.act_clear_fmt, self.act_plain]

        # Format (article text: the selection, or the whole article)
        self.act_upper = self._action(tr("&UPPERCASE"), lambda: self.format_text(textfmt.to_upper),
                                      tip=tr("Change the selection (or the whole article) to capitals"))
        self.act_lower = self._action(tr("&lowercase"), lambda: self.format_text(textfmt.to_lower),
                                      tip=tr("Change the selection (or the whole article) to small letters"))
        self.act_strip = self._action(tr("Remove Leading &Spaces"),
                                      lambda: self.format_text(textfmt.remove_leading_spaces),
                                      tip=tr("Remove spaces and tabs at the start of each line"))
        self.act_sort_az = self._action(tr("Sor&t Lines A–Z"), lambda: self.sort_lines(False),
                                        tip=tr("Sort the selected lines in alphabetical order"))
        self.act_sort_za = self._action(tr("Sort Lines &Z–A"), lambda: self.sort_lines(True),
                                        tip=tr("Sort the selected lines in reverse alphabetical order"))
        self.act_strip_returns = self._action(
            tr("Remove Leading Spaces and &Returns"),
            lambda: self.format_text(textfmt.remove_leading_spaces_and_returns),
            tip=tr("Remove quote marks and indentation and join wrapped lines into paragraphs "
                "(for pasted email)"))

        # Search
        self.act_find = self._action(tr("&Find..."), self.find_here, ["Ctrl+F", "Shift+F12"],
                                     icons.themed("edit-find", S.SP_FileDialogContentsView),
                                     tr("Search titles and articles of all nodes"))
        self.act_search_tree = self._action(
            tr("Search &Tree..."), self.search_tree, "Shift+F11",
            icons.themed("system-search", S.SP_FileDialogContentsView),
            tr("Search the titles and articles of the whole tree"))
        self.act_find_next = self._action(tr("Find &Next"), lambda: self.find_again(False), "F3")
        self.act_find_prev = self._action(tr("Find &Previous"), lambda: self.find_again(True), "Shift+F3")
        self.act_replace = self._action(tr("&Replace..."), lambda: self.show_find(True), "Ctrl+R")

        # Node (keys work while the tree has the focus)
        self.act_add_child = self._action(tr("Add &Child Node"), self.add_child_node, "Ins",
                                          icons.add_child(), tr("Add a node inside the selected one"),
                                          context_widget=t)
        self.act_add_after = self._action(tr("&Add Node Below"), self.add_node_after, ["Shift+Ins", "Return"],
                                          icons.add_sibling(), tr("Add a node below the selected one"),
                                          context_widget=t)
        self.act_add_before = self._action(tr("Add Node A&bove"), self.add_node_before, "Ctrl+Shift+Ins",
                                           tip=tr("Add a node above the selected one"), context_widget=t)
        self.act_rename = self._action(tr("&Rename"), self.rename_node, "F2",
                                       tip=tr("Rename the selected node"), context_widget=t)
        self.act_delete = self._action(tr("&Delete Node"), self.delete_node, "Del",
                                       icons.themed("edit-delete", S.SP_TrashIcon),
                                       tr("Delete the selected node and everything inside it"),
                                       context_widget=t)
        # Explicit keys: on Linux the standard Copy/Paste also include
        # Ctrl+Ins / Shift+Ins, which add nodes here.
        self.act_cut_node = self._action(tr("Cu&t Node"), self.cut_node, "Ctrl+X",
                                         tip=tr("Cut the selected node and its subnodes"), context_widget=t)
        self.act_copy_node = self._action(tr("C&opy Node"), self.copy_node, "Ctrl+C",
                                          tip=tr("Copy the selected node and its subnodes"), context_widget=t)
        self.act_paste_child = self._action(tr("&Paste Node (as Child)"), lambda: self.paste_node(True),
                                            "Ctrl+V", tip=tr("Paste inside the selected node"),
                                            context_widget=t)
        self.act_paste_node = self._action(tr("Paste Node &Below"), lambda: self.paste_node(False),
                                           "Ctrl+Shift+V", tip=tr("Paste below the selected node"),
                                           context_widget=t)
        self.act_copy_link = self._action(tr("Copy Node &Link Address"), self.copy_node_link, "Ctrl+Shift+H",
                                          tip=tr("Copy a node:// link to paste into another article"),
                                          context_widget=t)
        self.act_move_up = self._action(tr("Move &Up"), self.tree.move_up, "Shift+Up",
                                        icons.themed("go-up", S.SP_ArrowUp), tr("Move node up"),
                                        context_widget=t)
        self.act_move_down = self._action(tr("Move Do&wn"), self.tree.move_down, "Shift+Down",
                                          icons.themed("go-down", S.SP_ArrowDown), tr("Move node down"),
                                          context_widget=t)
        self.act_move_left = self._action(tr("Move &Left (out a level)"), self.tree.move_left,
                                          "Shift+Left", icons.themed("go-previous", S.SP_ArrowLeft),
                                          tr("Move node out one level"), context_widget=t)
        self.act_move_right = self._action(tr("Move R&ight (in a level)"), self.tree.move_right,
                                           "Shift+Right", icons.themed("go-next", S.SP_ArrowRight),
                                           tr("Move node in one level"), context_widget=t)
        self.act_next_sibling = self._action(tr("&Next Sibling"), lambda: self.tree.select_sibling(1),
                                             "Alt+Down", context_widget=t)
        self.act_prev_sibling = self._action(tr("Pre&vious Sibling"), lambda: self.tree.select_sibling(-1),
                                             "Alt+Up", context_widget=t)
        self.act_sort = self._action(tr("&Sort Subnodes (One Level)"), self.sort_children, "Ctrl+Shift+S",
                                     tip=tr("Sort the nodes inside the selected node by title"),
                                     context_widget=t)
        self.act_sort_all = self._action(tr("Sort &Whole Tree (All Levels)"), self.sort_whole_tree)
        self.act_siblings_right = self._action(
            tr("Next Siblings Move Right"), self.move_next_siblings_right,
            tip=tr("The nodes below the selected one (same level) move inside it"))
        self.act_children_left = self._action(
            tr("All Children Move Left"), self.move_children_left,
            tip=tr("The nodes inside the selected one move out, to just below it"))
        self.icon_group = QActionGroup(self)
        self.act_icons = {}
        for kind, (label, _color) in treestyle.NOTE_ICONS.items():
            act = QAction(treestyle.note_icon(kind), tr(label), self, checkable=True)
            act.triggered.connect(lambda _c=False, k=kind: self.set_note_look(icon=k))
            self.icon_group.addAction(act)
            self.act_icons[kind] = act
        self.act_colors = {}
        self.color_group = QActionGroup(self)
        for label, value in [(N_("Default"), "")] + list(treestyle.NOTE_COLORS.items()):
            pm = QPixmap(14, 14)
            pm.fill(QColor(value) if value else Qt.transparent)
            act = QAction(QIcon(pm), tr(label), self, checkable=True)
            act.triggered.connect(lambda _c=False, v=value: self.set_note_look(color=v))
            self.color_group.addAction(act)
            self.act_colors[value] = act
        self.act_color_custom = self._action(tr("Other Colour..."), self.choose_note_color)
        self.act_copy_name = self._action(tr("Copy Node &Name"), self.copy_node_name,
                                          tip=tr("Copy the title of the selected node"))
        self.act_paste_name = self._action(tr("Paste Node Na&me"), self.paste_node_name,
                                           tip=tr("Rename the selected node to the text on the clipboard"))

        # View
        self.act_word_wrap = self._action(tr("&Word Wrap"), self.set_word_wrap, checkable=True)
        self.act_classic_tree = self._action(tr("C&lassic Tree Look"), self.set_classic_tree, checkable=True,
                                             tip=tr("Folder icons, dotted lines and +/- boxes in the tree"))
        self.view_group = QActionGroup(self)
        self.act_view_modes = {}
        for mode, label in (("both", tr("Tree &and Article")), ("tree", tr("Tree O&nly")),
                            ("article", tr("Article Onl&y"))):
            act = QAction(label, self, checkable=True)
            act.triggered.connect(lambda _c=False, m=mode: self.set_view_mode(m))
            self.view_group.addAction(act)
            self.act_view_modes[mode] = act
        self.act_focus = self._action(tr("&Focus on Branch"), self.focus_branch, "Ctrl+]",
                                      tip=tr("Show only the selected node and the nodes inside it"))
        self.act_focus_out = self._action(tr("Focus &Out One Level"), self.focus_out, "Ctrl+[",
                                          tip=tr("Show the branch one level up"))
        self.act_unfocus = self._action(tr("Show &Whole Tree"), lambda: self.set_tab_root(None),
                                        tip=tr("Show the whole tree again in this tab"))
        self.act_new_tab = self._action(tr("Open Branch in New &Tab"), self.open_branch_tab, "Ctrl+T",
                                        tip=tr("Open the selected branch in a tab of its own"))
        self.act_close_tab = self._action(tr("Close Ta&b"), lambda: self.close_tab(self.tabs.currentIndex()),
                                          "Ctrl+W")
        self.act_next_tab = self._action(tr("Next Tab"), lambda: self._step_tab(1), "Ctrl+PgDown")
        self.act_prev_tab = self._action(tr("Previous Tab"), lambda: self._step_tab(-1), "Ctrl+PgUp")
        self.act_expand_all = self._action(tr("&Expand All"), self.tree.expandAll)
        self.act_collapse_all = self._action(tr("&Collapse All"), self.tree.collapseAll)
        self.act_expand_one = self._action(tr("Expand Selected Node (One Level)"),
                                           lambda: self.expand_branch(True, False))
        self.act_expand_branch = self._action(tr("Expand Selected Node (All Levels)"),
                                              lambda: self.expand_branch(True, True))
        self.act_collapse_branch = self._action(tr("Collapse Selected Node"),
                                                lambda: self.expand_branch(False, True))
        self.act_switch_pane = self._action(tr("&Switch Pane"), self.switch_pane, ["F6", "Ctrl+Tab"],
                                            tip=tr("Jump between the tree and the article"))
        self.act_fonts = self._action(tr("&Fonts..."), lambda: self.choose_font(self._zoom_target()),
                                      tip=tr("Fonts and sizes of the interface, the tree and the article"))
        self.act_article_font = self._action(tr("&Article Font..."), lambda: self.choose_font("editor"))
        self.act_tree_font = self._action(tr("&Tree Font..."), lambda: self.choose_font("tree"))
        self.act_reset_fonts = self._action(tr("&Reset Fonts"), self.reset_fonts,
                                            tip=tr("Default fonts and text sizes for the interface, tree and article"))
        self.act_zoom_in = self._action(tr("&Larger Text"), lambda: self.zoom_text(self._zoom_target(), 1),
                                        ["Ctrl+=", "Ctrl++"],
                                        tip=tr("Make the text of the tree or the article (where you are) larger"))
        self.act_zoom_out = self._action(tr("&Smaller Text"), lambda: self.zoom_text(self._zoom_target(), -1),
                                         "Ctrl+-",
                                         tip=tr("Make the text of the tree or the article (where you are) smaller"))
        self.act_zoom_reset = self._action(tr("&Normal Text Size"), lambda: self.zoom_text(self._zoom_target(), 0),
                                           "Ctrl+0")
        self.act_tree_larger = self._action(tr("&Tree Text Larger"), lambda: self.zoom_text("tree", 1))
        self.act_tree_smaller = self._action(tr("Tree Text S&maller"), lambda: self.zoom_text("tree", -1))
        self.act_article_larger = self._action(tr("&Article Text Larger"), lambda: self.zoom_text("editor", 1))
        self.act_article_smaller = self._action(tr("Article Text Sm&aller"), lambda: self.zoom_text("editor", -1))
        self.tree_icon_group = QActionGroup(self)
        self.act_tree_icon_sizes = {}
        for label, px in TREE_ICON_SIZES.items():
            act = QAction(tr("{label} ({px} px)").format(label=tr(label), px=px), self, checkable=True)
            act.triggered.connect(lambda _c=False, n=px: self.set_tree_icon_size(n))
            self.tree_icon_group.addAction(act)
            self.act_tree_icon_sizes[px] = act
        self.act_pane_colors = self._action(tr("Colo&urs..."), self.choose_pane_colors,
                                            tip=tr("Background and text colours of the tree and the article"))

        # Options
        self.startup_group = QActionGroup(self)
        self.act_startup = {}
        for mode, label in STARTUP_MODES.items():
            act = QAction(tr(label), self, checkable=True)
            act.triggered.connect(lambda _c=False, m=mode: self.settings.setValue("options/startup", m))
            self.startup_group.addAction(act)
            self.act_startup[mode] = act
        self.act_open_last = self.act_startup["reopen"]
        self.close_group = QActionGroup(self)
        self.act_close_modes = {}
        for mode, label in CLOSE_MODES.items():
            act = QAction(tr(label), self, checkable=True)
            act.triggered.connect(lambda _c=False, m=mode: self.settings.setValue("options/on_close", m))
            self.close_group.addAction(act)
            self.act_close_modes[mode] = act
        self.act_tab_switch = self._action(tr("Use &Tab to Switch Between Tree and Article"),
                                           self.set_tab_switch, checkable=True,
                                           tip=tr("Tab switches panes; Ctrl+Tab then types a tab in the article"))
        self.act_tray_minimize = self._action(
            tr("&Minimize to Tray Instead of the Taskbar"),
            lambda on: self.settings.setValue("options/tray_on_minimize", on), checkable=True)
        self.act_portable = self._action(
            tr("Keep Settings &Next to the Program"), self.set_portable, checkable=True,
            tip=tr("Store settings in {INI_NAME} beside the program, for use from a USB stick").format(INI_NAME=portable.INI_NAME))
        self.act_backup = self._action(
            tr("Keep a &Backup Copy (.bak) When Saving"),
            lambda on: self.settings.setValue("options/backup", on), checkable=True)
        self.act_autosave = self._action(tr("&Auto-save Every {AUTOSAVE_MINUTES} Minutes").format(AUTOSAVE_MINUTES=AUTOSAVE_MINUTES),
                                         self.set_autosave, checkable=True)
        self.act_autosave_copy = self._action(
            tr("Auto-save a Backup &Copy (name-copy.hjt) Every {AUTOSAVE_MINUTES} Minutes and on Close").format(
                AUTOSAVE_MINUTES=AUTOSAVE_MINUTES),
            self.set_autosave_copy, checkable=True,
            tip=tr("Unsaved changes go to a second file next to yours; the file itself changes only when you save"))
        self.act_paste_plain_others = self._action(
            tr("Paste Text From Other Programs &Without Formatting"), self.set_paste_plain_others,
            checkable=True,
            tip=tr("Text copied from web pages, email and other programs is pasted as plain text; "
                   "text copied in Twigpad keeps its formatting"))
        self.act_auto_paste = self._action(
            tr("Automatic &Paste"), self.set_auto_paste, checkable=True,
            tip=tr("Text copied in other programs is added to the current article"))
        self.act_spell = self._action(tr("Check &Spelling"), self.set_spell_check, checkable=True,
                                      tip=tr("Underline misspelled words in articles"))
        self.spell_group = QActionGroup(self)
        self.act_spell_langs = {}
        self.act_file_types = self._action(
            tr("Open .hjt Files with Twigpad"), lambda: self.make_file_default(),
            tip=tr("Double-clicking a .hjt or .twig file in your file manager opens it in Twigpad"))
        self.act_reset_settings = self._action(
            tr("&Reset All Settings to Defaults..."), self.reset_settings,
            tip=tr("Put every option back the way it was when Twigpad was installed (notes are not touched)"))
        self.act_download_langs = self._action(
            tr("&Download Languages..."), self.show_dictionaries,
            tip=tr("Download spell-checking dictionaries for more languages"))

        self.act_about = self._action(tr("&About {APP_NAME}").format(APP_NAME=APP_NAME), self.about)
        self.act_donate = self._action(tr("&Support the Developer (Donate)..."),
                                       lambda: self.open_web(developer.DONATE_URL),
                                       icon=treestyle.note_icon("heart"),
                                       tip=tr("Donate to {DEVELOPER} with PayPal").format(DEVELOPER=developer.DEVELOPER))
        self.act_more_apps = self._action(tr("&More Apps by {COMPANY}...").format(COMPANY=developer.COMPANY), self.show_more_apps,
                                          tip=tr("Other apps by the developer of Twigpad"))
        self.act_report_bug = self._action(tr("&Report a Bug..."), self.report_bug,
                                           tip=tr("Report a problem on GitHub (opens your web browser)"))
        self.act_request_feature = self._action(
            tr("Request a &Feature..."), self.request_feature,
            tip=tr("Suggest an idea for Twigpad on GitHub (opens your web browser)"))
        self.act_shortcuts = self._action(
            tr("&Keyboard Shortcuts"), self.show_shortcuts, ["F1", "Ctrl+/"],
            tip=tr("Every keyboard shortcut in Twigpad, with a search box"))
        self.act_developer = self._action(tr("About the &Developer"),
                                          lambda: self.open_web(developer.DEVELOPER_URL),
                                          tip=tr("{DEVELOPER}'s page on the web").format(DEVELOPER=developer.DEVELOPER))

        self.theme_group = QActionGroup(self)
        self.act_themes = {}
        for name, label in theme.THEMES.items():
            act = QAction(tr(label), self, checkable=True)
            act.triggered.connect(lambda _c=False, n=name: self.set_theme(n))
            self.theme_group.addAction(act)
            self.act_themes[name] = act

        self.language_group = QActionGroup(self)
        self.act_languages = {}
        for code, label in [(i18n.AUTO, tr("&Automatic (Follow the Desktop)"))] + list(i18n.LANGUAGES.items()):
            act = QAction(label, self, checkable=True)
            act.triggered.connect(lambda _c=False, c=code: self.set_language(c))
            self.language_group.addAction(act)
            self.act_languages[code] = act
        choice = self.settings.value("view/language", i18n.AUTO, type=str)
        self.act_languages.get(choice, self.act_languages[i18n.AUTO]).setChecked(True)

    def _create_menus(self) -> None:
        mb = self.menuBar()
        m = mb.addMenu(tr("&File"))
        m.addActions([self.act_new, self.act_open])
        self.recent_menu = m.addMenu(tr("Open &Recent"))
        self.recent_menu.aboutToShow.connect(self._fill_recent_menu)
        m.addActions([self.act_save, self.act_save_as])
        m.addSeparator()
        sub = m.addMenu(tr("&Import"))
        sub.addActions([self.act_import_tree, self.act_import_text, self.act_import_csv])
        sub.addSeparator()
        sub.addAction(self.act_replace_article)
        sub = m.addMenu(tr("&Export"))
        text = sub.addMenu(tr("As &Text"))
        text.addActions([self.act_export_node, self.act_export_branch, self.act_export_all])
        page = sub.addMenu(tr("As &HTML Web Page"))
        page.addActions([self.act_html_node, self.act_html_branch, self.act_html_all])
        sub.addAction(self.act_export_tree)
        sub = m.addMenu(tr("&Backup && Restore"))
        sub.addActions([self.act_make_backup, self.act_restore_backup])
        m.addSeparator()
        m.addActions([self.act_print, self.act_print_node, self.act_print_all])
        m.addSeparator()
        m.addAction(self.act_read_only)
        m.addActions([self.act_set_password, self.act_remove_password])
        m.addSeparator()
        m.addActions([self.act_tray, self.act_exit])

        m = mb.addMenu(tr("&Edit"))
        m.aboutToShow.connect(self._update_undo_actions)
        m.addActions([self.act_undo, self.act_redo])
        m.addSeparator()
        m.addActions([self.act_cut, self.act_copy, self.act_paste, self.act_paste_plain, self.act_delete_text])
        m.addSeparator()
        m.addAction(self.act_select_all)
        m.addSeparator()
        m.addActions([self.act_date, self.act_time, self.act_datetime])
        m.addSeparator()
        m.addAction(self.act_word_count)
        m.addSeparator()
        m.addAction(self.act_follow_link)
        sub = m.addMenu(tr("&Insert"))
        sub.addActions([self.act_link_file, self.act_link_folder])
        sub.addSeparator()
        sub.addAction(self.act_insert_file)

        m = mb.addMenu(tr("F&ormat"))
        m.addActions([self.act_bold, self.act_italic, self.act_underline, self.act_strike])
        m.addSeparator()
        m.addActions([self.act_text_color, self.act_highlight, self.act_mark, self.act_unmark,
                      self.act_char_font, self.act_bigger, self.act_smaller])
        sub = m.addMenu(tr("Paragraph &Style"))
        sub.addActions(list(self.act_styles.values()))
        sub = m.addMenu(tr("&Alignment"))
        sub.addActions(list(self.act_align.values()))
        m.addActions([self.act_bullets, self.act_numbers])
        m.addSeparator()
        sub = m.addMenu(tr("&Insert"))
        sub.addActions([self.act_image, self.act_table, self.act_hr])
        sub = m.addMenu(tr("Ta&ble"))
        sub.addActions([self.act_row, self.act_col, self.act_del_row, self.act_del_col])
        self.table_menu = sub
        m.addSeparator()
        m.addActions([self.act_clear_fmt, self.act_plain])
        m.addSeparator()
        m.addActions([self.act_upper, self.act_lower])
        m.addActions([self.act_sort_az, self.act_sort_za])
        m.addSeparator()
        m.addActions([self.act_strip, self.act_strip_returns])

        m = mb.addMenu(tr("&Search"))
        m.addActions([self.act_find, self.act_search_tree, self.act_find_next, self.act_find_prev])
        m.addSeparator()
        m.addAction(self.act_replace)

        m = mb.addMenu(tr("&Node"))
        m.addActions(self._node_menu_actions())

        m = mb.addMenu(tr("&View"))
        m.addActions(list(self.act_view_modes.values()))
        m.addSeparator()
        m.addActions([self.act_word_wrap, self.act_classic_tree])
        sub = m.addMenu(tr("&Theme"))
        sub.addActions(list(self.act_themes.values()))
        sub = m.addMenu(tr("&Language"))
        sub.addAction(self.act_languages[i18n.AUTO])
        sub.addSeparator()
        sub.addActions([a for c, a in self.act_languages.items() if c != i18n.AUTO])
        m.addSeparator()
        m.addActions([self.act_focus, self.act_focus_out, self.act_unfocus])
        m.addSeparator()
        m.addActions([self.act_new_tab, self.act_close_tab, self.act_next_tab, self.act_prev_tab])
        m.addSeparator()
        m.addActions([self.act_expand_one, self.act_expand_branch, self.act_collapse_branch])
        m.addActions([self.act_expand_all, self.act_collapse_all])
        m.addSeparator()
        panels = m.addMenu(tr("&Panels"))
        for panel, key in ((self.backlinks_panel, "Ctrl+Shift+B"), (self.tags_panel, "Ctrl+Shift+G")):
            act = panel.toggleViewAction()
            act.setShortcut(QKeySequence(key))
            panels.addAction(act)
        m.addSeparator()
        m.addActions([self.act_fonts, self.act_reset_fonts, self.act_pane_colors])
        sub = m.addMenu(tr("Text Si&ze"))
        sub.addActions([self.act_zoom_in, self.act_zoom_out, self.act_zoom_reset])
        sub.addSeparator()
        sub.addActions([self.act_tree_larger, self.act_tree_smaller, self.act_article_larger,
                        self.act_article_smaller])
        sub = m.addMenu(tr("Tree &Icon Size"))
        sub.addActions(list(self.act_tree_icon_sizes.values()))
        m.addSeparator()
        self.view_menu = m
        m.addAction(self.act_switch_pane)

        m = mb.addMenu(tr("&Options"))
        self.options_menu = m
        sub = m.addMenu(tr("At &Startup"))
        sub.addActions(list(self.act_startup.values()))
        sub = m.addMenu(tr("When &Closing With Unsaved Changes"))
        sub.addActions(list(self.act_close_modes.values()))
        m.addSeparator()
        m.addActions([self.act_backup, self.act_autosave, self.act_autosave_copy])
        m.addSeparator()
        m.addActions([self.act_tab_switch, self.act_tray_minimize, self.act_portable])
        m.addSeparator()
        m.addActions([self.act_paste_plain_others, self.act_auto_paste])
        m.addSeparator()
        m.addAction(self.act_spell)
        self.spell_lang_menu = m.addMenu(tr("Spelling &Language"))
        self._fill_spell_languages()
        m.addSeparator()
        m.addActions([self.act_file_types, self.act_reset_settings])

        m = mb.addMenu(tr("&Help"))
        m.addAction(self.act_shortcuts)
        m.addSeparator()
        m.addActions([self.act_report_bug, self.act_request_feature])
        m.addSeparator()
        m.addActions([self.act_donate, self.act_more_apps, self.act_developer])
        m.addSeparator()
        m.addAction(self.act_about)

        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        self.tree.installEventFilter(self)
        self.tree.viewport().installEventFilter(self)   # Ctrl+wheel resizes the tree text

    def _node_menu_actions(self) -> List[QAction]:
        sep = lambda: self._separator()  # noqa: E731
        if not hasattr(self, "_look_menu"):
            self._look_menu = QMenu(tr("Icon and &Colour"), self)
            self._look_menu.addActions(list(self.act_icons.values()))
            self._look_menu.addSeparator()
            self._look_menu.addActions(list(self.act_colors.values()))
            self._look_menu.addAction(self.act_color_custom)
            self._look_menu.aboutToShow.connect(self._sync_look_menu)
        self._update_undo_actions()
        return [self.act_tree_undo, self.act_tree_redo, sep(),
                self.act_add_child, self.act_add_after, self.act_add_before, sep(),
                self.act_rename, self.act_delete, sep(),
                self.act_cut_node, self.act_copy_node, self.act_paste_child, self.act_paste_node, sep(),
                self.act_copy_name, self.act_paste_name, self.act_copy_link,
                self._look_menu.menuAction(), sep(),
                self.act_move_up, self.act_move_down, self.act_move_left, self.act_move_right,
                self.act_siblings_right, self.act_children_left, sep(),
                self.act_prev_sibling, self.act_next_sibling, sep(),
                self.act_sort, self.act_sort_all]

    def _separator(self) -> QAction:
        a = QAction(self)
        a.setSeparator(True)
        return a

    @staticmethod
    def _fit_menu(menu: QMenu) -> None:
        """Styled menus can measure a long item ("Undo Delete “...”", or a
        long translation) too narrow, so its text runs into the shortcut
        column. Make the menu wide enough for its longest item."""
        fm = menu.fontMetrics()
        widest = max((fm.horizontalAdvance(a.text().replace("&", "")) +
                      fm.horizontalAdvance(a.shortcut().toString(QKeySequence.NativeText))
                      for a in menu.actions() if not a.isSeparator() and a.isVisible()), default=0)
        menu.setMinimumWidth(min(widest + 120, 760))

    def _fit_menus(self, menu: QMenu) -> None:
        """Fit ``menu`` and its submenus each time they open."""
        menu.aboutToShow.connect(lambda m=menu: self._fit_menu(m))
        for a in menu.actions():
            if a.menu() is not None:
                self._fit_menus(a.menu())

    def _build_tree_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addActions(self._node_menu_actions())
        self._fit_menu(menu)
        return menu

    def _tree_menu(self, pos) -> None:
        self._build_tree_menu().exec_(self.tree.viewport().mapToGlobal(pos))

    def _create_toolbar(self) -> None:
        """The classic five toolbars, in the classic order: File, Article Edit,
        Tree Edit, View and Navigate, plus an Extras toolbar (off at first)
        for Twigpad's own commands. Right-click the toolbar area or use
        View > Toolbars to show or hide them; drag a handle to move one."""
        S = QStyle
        self.act_options = QAction(icons.themed_drawn("preferences-system", icons.wrench), tr("Options"), self)
        self.act_options.setToolTip(tr("Options"))
        self.act_options.setStatusTip(tr("Program options"))
        self.act_options.setMenu(self.options_menu)
        self.act_options.triggered.connect(self._show_options_menu)
        self.act_focus.setIcon(icons.themed("zoom-in", S.SP_FileDialogContentsView))
        self.act_unfocus.setIcon(icons.themed("zoom-original", S.SP_FileDialogListView))
        self.act_word_wrap.setIcon(icons.themed("format-justify-fill", S.SP_FileDialogDetailedView))
        self.act_follow_link.setIcon(icons.themed_drawn("applications-internet", icons.globe))
        self._set_drawn_icons()
        bars = [
            ("file-bar", tr("File"), [self.act_new, self.act_open, self.act_save, self.act_print, None,
                                  self.act_options]),
            ("article-edit-bar", tr("Article Edit"), [self.act_cut, self.act_copy, self.act_paste,
                                                  self.act_delete_text]),
            ("tree-edit-bar", tr("Tree Edit"), [self.act_add_child, self.act_add_before, self.act_add_after,
                                            self.act_delete, self.act_rename]),
            ("view-bar", tr("View"), [self.act_find, self.act_search_tree, None,
                                  self.act_view_modes["both"], self.act_view_modes["tree"],
                                  self.act_view_modes["article"], None, self.act_word_wrap]),
            ("navigate-bar", tr("Navigate"), [self.act_follow_link, None, self.act_move_up, self.act_move_down,
                                          self.act_move_left, self.act_move_right, None,
                                          self.act_expand_branch, self.act_collapse_branch]),
            ("extras-bar", tr("Extras"), [self.act_undo, self.act_redo, None, self.act_bold, self.act_italic,
                                      None, self.act_focus, self.act_unfocus]),
        ]
        self.toolbars = {}
        sub = self.view_menu.addMenu(tr("Tool&bars"))
        for name, title, acts in bars:
            tb = self.addToolBar(title)
            tb.setObjectName(name)
            tb.setMovable(True)
            for a in acts:
                if a is None:
                    tb.addSeparator()
                else:
                    tb.addAction(a)
            self.toolbars[name] = tb
            sub.addAction(tb.toggleViewAction())
        sub.addSeparator()
        sizes = sub.addMenu(tr("&Icon Size"))
        self.icon_size_group = QActionGroup(self)
        self.act_icon_sizes = {}
        for label, px in TOOLBAR_ICON_SIZES.items():
            act = QAction(tr("{label} ({px} px)").format(label=tr(label), px=px), self, checkable=True)
            act.triggered.connect(lambda _c=False, n=px: self.set_toolbar_icon_size(n))
            self.icon_size_group.addAction(act)
            sizes.addAction(act)
            self.act_icon_sizes[px] = act
        self.set_toolbar_icon_size(DEFAULT_TOOLBAR_ICON_SIZE, remember=False)
        labels = sub.addMenu(tr("Button &Labels"))
        self.toolbar_label_group = QActionGroup(self)
        self.act_toolbar_labels = {}
        for key, (label, _style) in TOOLBAR_LABELS.items():
            act = QAction(tr(label), self, checkable=True)
            act.triggered.connect(lambda _c=False, k=key: self.set_toolbar_labels(k))
            self.toolbar_label_group.addAction(act)
            labels.addAction(act)
            self.act_toolbar_labels[key] = act
        self._set_short_labels()
        self.set_toolbar_labels("icons", remember=False)
        sub.addSeparator()
        sub.addAction(self._action(tr("Show &All"), lambda: self._show_toolbars(True)))
        sub.addAction(self._action(tr("&Hide All"), lambda: self._show_toolbars(False)))
        button = self.toolbars["file-bar"].widgetForAction(self.act_options)
        if isinstance(button, QToolButton):
            button.setPopupMode(QToolButton.InstantPopup)
        self.toolbars["extras-bar"].hide()   # Twigpad's own; off until turned on

    def set_toolbar_icon_size(self, px: int, remember: bool = True) -> None:
        if px not in self.act_icon_sizes:
            px = DEFAULT_TOOLBAR_ICON_SIZE
        self.act_icon_sizes[px].setChecked(True)
        for tb in self.toolbars.values():
            tb.setIconSize(QSize(px, px))
        if remember:
            self.settings.setValue("view/toolbar_icon_size", px)
            self.arrange_toolbars()

    def set_toolbar_labels(self, key: str, remember: bool = True) -> None:
        """Icons only, or with their names beside or under them."""
        if key not in TOOLBAR_LABELS:
            key = "icons"
        self.act_toolbar_labels[key].setChecked(True)
        for tb in self.toolbars.values():
            tb.setToolButtonStyle(TOOLBAR_LABELS[key][1])
        if remember:
            self.settings.setValue("view/toolbar_labels", key)
            self.arrange_toolbars()

    def arrange_toolbars(self) -> None:
        """Put the top toolbars on as many rows as they need, in their usual
        order, so no button is hidden behind an overflow arrow."""
        bars = [tb for tb in self.toolbars.values()
                if self.toolBarArea(tb) == Qt.TopToolBarArea and not tb.isHidden()]
        for tb in bars:
            self.removeToolBarBreak(tb)
            self.removeToolBar(tb)
        room = max(400, self.width() - 8)
        used = 0
        for tb in bars:
            need = tb.sizeHint().width()
            if used and used + need > room:
                self.addToolBarBreak(Qt.TopToolBarArea)
                used = 0
            self.addToolBar(Qt.TopToolBarArea, tb)
            tb.show()
            used += need

    def _set_short_labels(self) -> None:
        """Short names for buttons with labels; the tooltips keep the full names."""
        short = {
            self.act_new: tr("New"), self.act_open: tr("Open"), self.act_save: tr("Save"), self.act_print: tr("Print"),
            self.act_options: tr("Options"), self.act_cut: tr("Cut"), self.act_copy: tr("Copy"), self.act_paste: tr("Paste"),
            self.act_delete_text: tr("Delete"), self.act_add_child: tr("Child"), self.act_add_before: tr("Before"),
            self.act_add_after: tr("After"), self.act_delete: tr("Remove"), self.act_rename: tr("Rename"),
            self.act_find: tr("Find"), self.act_search_tree: tr("Search"), self.act_view_modes["both"]: tr("Both"),
            self.act_view_modes["tree"]: tr("Tree"), self.act_view_modes["article"]: tr("Article"),
            self.act_word_wrap: tr("Wrap"), self.act_follow_link: tr("Link"), self.act_move_up: tr("Up"),
            self.act_move_down: tr("Down"), self.act_move_left: tr("Left"), self.act_move_right: tr("Right"),
            self.act_expand_branch: tr("Expand"), self.act_collapse_branch: tr("Collapse"), self.act_undo: tr("Undo"),
            self.act_redo: tr("Redo"), self.act_bold: tr("Bold"), self.act_italic: tr("Italic"), self.act_focus: tr("Focus"),
            self.act_unfocus: tr("Whole Tree"),
        }
        for act, text in short.items():
            tip = act.toolTip()
            act.setIconText(text)
            act.setToolTip(tip)

    def _show_toolbars(self, on: bool) -> None:
        for tb in self.toolbars.values():
            tb.setVisible(on)

    def _show_options_menu(self) -> None:
        button = self.toolbars["file-bar"].widgetForAction(self.act_options)
        if button is not None and button.isVisible():
            self.options_menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _create_statusbar(self) -> None:
        sb = self.statusBar()
        self.nodes_label = QLabel()
        self.cursor_label = QLabel()
        self.read_only_label = QLabel(" " + tr("Read only") + " ")
        self.read_only_label.setVisible(False)
        self.words_label = QLabel()
        self.crypto_label = QLabel(" " + tr("Password protected") + " ")
        self.crypto_label.setVisible(False)
        # A coloured box that shows while there are unsaved changes; a click saves.
        self.unsaved_button = QToolButton()
        self.unsaved_button.setObjectName("unsaved-marker")
        self.unsaved_button.setText(tr("Not saved"))
        self.unsaved_button.setToolTip(tr("This file has changes that are not saved. Click to save them (Ctrl+S)."))
        self.unsaved_button.setCursor(Qt.PointingHandCursor)
        self.unsaved_button.setAutoRaise(False)
        self.unsaved_button.setStyleSheet(
            "QToolButton#unsaved-marker { background: #e8a33d; color: #1d1d1d; border: 1px solid #c4852a;"
            " border-radius: 3px; padding: 0px 8px; font-weight: 600; }"
            "QToolButton#unsaved-marker:hover { background: #f0b75c; }")
        self.unsaved_button.clicked.connect(self.save)
        self.unsaved_button.setVisible(self.isWindowModified())
        sb.addPermanentWidget(self.unsaved_button)
        sb.addPermanentWidget(self.crypto_label)
        sb.addPermanentWidget(self.read_only_label)
        sb.addPermanentWidget(self.words_label)
        sb.addPermanentWidget(self.nodes_label)
        sb.addPermanentWidget(self.cursor_label)
        self._update_cursor_label()

    # ============================================================ settings

    def _restore_settings(self) -> None:
        s = self.settings
        geo = s.value("window/geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(1000, 680)
        state = s.value("window/state")
        if state is not None:
            self.restoreState(state)
        split = s.value("window/splitter")
        if split is not None:
            self.splitter.restoreState(split)
        self.act_word_wrap.setChecked(s.value("editor/word_wrap", True, type=bool))
        self.set_word_wrap(self.act_word_wrap.isChecked())
        self.act_classic_tree.setChecked(s.value("tree/classic", True, type=bool))
        self.tree.set_classic(self.act_classic_tree.isChecked())
        mode = s.value("view/mode", "both", type=str)
        self.set_view_mode(mode if mode in VIEW_MODES else "both")
        self.apply_text_sizes()
        self.set_tree_icon_size(s.value("view/tree_icon_size", 16, type=int), remember=False)
        startup = s.value("options/startup", "", type=str)
        if startup not in STARTUP_MODES:   # older setting: a plain on/off
            startup = "reopen" if s.value("options/open_last", True, type=bool) else "new"
        self.act_startup[startup].setChecked(True)
        on_close = s.value("options/on_close", "ask", type=str)
        self.act_close_modes[on_close if on_close in CLOSE_MODES else "ask"].setChecked(True)
        self.act_tab_switch.setChecked(s.value("options/tab_switch", False, type=bool))
        self.act_paste_plain_others.setChecked(s.value("options/paste_plain", True, type=bool))
        self.editor.plain_from_others = self.act_paste_plain_others.isChecked()
        self.set_tab_switch(self.act_tab_switch.isChecked())
        self.act_tray_minimize.setChecked(s.value("options/tray_on_minimize", False, type=bool))
        self.act_portable.blockSignals(True)
        self.act_portable.setChecked(self._using_portable())
        self.act_portable.blockSignals(False)
        self.set_toolbar_icon_size(s.value("view/toolbar_icon_size", DEFAULT_TOOLBAR_ICON_SIZE, type=int),
                                   remember=False)
        self.set_toolbar_labels(s.value("view/toolbar_labels", "icons", type=str), remember=False)
        name = s.value("view/theme", "auto", type=str)
        name = name if name in theme.THEMES else "auto"
        self.act_themes[name].setChecked(True)
        theme.apply(name)
        self._theme_changed()
        self.act_backup.setChecked(s.value("options/backup", True, type=bool))
        self.act_autosave.setChecked(s.value("options/autosave", False, type=bool))
        self.act_autosave_copy.setChecked(s.value("options/autosave_copy", False, type=bool))
        self.set_autosave(self.act_autosave.isChecked())
        self.set_autosave_copy(self.act_autosave_copy.isChecked())
        langs = spell.available_languages()
        lang = s.value("spell/language", "", type=str)
        if lang not in langs:
            lang = spell.best_language(QLocale().name(), langs) or ""
        if lang:
            self.act_spell_langs[lang].setChecked(True)
        self._spell_language = lang
        self.act_spell.setChecked(bool(lang) and s.value("spell/on", True, type=bool))

    def reload_settings(self) -> None:
        """Show settings that were changed behind the window's back (restored
        from a backup, or reset to the defaults)."""
        self._restore_settings()
        self._load_speller()
        self.apply_pane_colors()
        self._fill_recent_menu()

    def make_file_default(self, quiet: bool = False) -> bool:
        """Make the desktop open .hjt and .twig files with Twigpad."""
        from .. import desktop
        self.settings.setValue("options/file_types_asked", True)
        if desktop.is_default():
            if not quiet:
                popups.success(self, tr("{APP_NAME} already opens .hjt files").format(APP_NAME=APP_NAME),
                               tr("Double-click a .hjt or .twig file in your file manager to open it here."))
            return True
        try:
            desktop.make_default()
        except OSError as exc:
            popups.warning(self, tr("Could not change the default app"), str(exc))
            return False
        if not quiet:
            popups.success(self, tr(".hjt files now open with {APP_NAME}").format(APP_NAME=APP_NAME),
                           tr("Double-click a .hjt or .twig file in your file manager to open it here. "
                           "To choose another app later, right-click a file and use Open With."))
        return True

    def offer_file_association(self) -> None:
        """Once, after the first start: offer to open .hjt files with Twigpad."""
        from .. import desktop
        if (self.settings.value("options/file_types_asked", False, type=bool)
                or desktop.in_flatpak() or desktop.in_snap()):
            return
        self.settings.setValue("options/file_types_asked", True)
        if desktop.is_default():
            return
        if popups.confirm(self, tr("Open .hjt files with {APP_NAME}?").format(APP_NAME=APP_NAME),
                          tr("Then double-clicking a .hjt or .twig notes file in your file manager opens it in {APP_NAME}. You can change this later in Options.").format(APP_NAME=APP_NAME),
                          ok=tr("Use {APP_NAME}").format(APP_NAME=APP_NAME), cancel=tr("Not Now")):
            self.make_file_default()

    # Kept by Reset All Settings: they are the user's data, not options.
    KEEP_ON_RESET = ("files/recent", "files/last_dir", "spell/words", "options/file_types_asked", "view/language")

    def reset_settings(self, confirm: bool = True) -> bool:
        """Every option back to its default; notes, recent files and the
        spelling words you added are kept."""
        if confirm and not popups.confirm(
                self, tr("Reset all settings?"),
                tr("Theme, fonts, text sizes, toolbars, colours, window layout and every option go back to how they were when {APP_NAME} was installed. Your notes files, the recent files list and the words you added to the dictionary are kept.").format(APP_NAME=APP_NAME),
                ok=tr("Reset Settings"), danger=True, kind=popups.WARNING, default_ok=False):
            return False
        kept = {key: self.settings.value(key) for key in self.KEEP_ON_RESET if self.settings.contains(key)}
        self.settings.clear()
        for key, value in kept.items():
            self.settings.setValue(key, value)
        self.settings.sync()
        for name, tb in self.toolbars.items():
            tb.setVisible(name != "extras-bar")
        for panel in (self.backlinks_panel, self.tags_panel):
            panel.hide()
        if self.act_auto_paste.isChecked():
            self.act_auto_paste.trigger()
        self.showNormal()
        self.reload_settings()
        self.splitter.setSizes([300, 700])
        self.statusBar().showMessage(tr("All settings are back to their defaults."), 6000)
        return True

    def make_backup(self, zip_path: Optional[str] = None) -> bool:
        from . import backupdialog
        return backupdialog.run_backup(self, zip_path)

    def restore_backup(self, zip_path: Optional[str] = None, confirm: bool = True):
        from . import backupdialog
        return backupdialog.run_restore(self, zip_path, confirm)

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue("window/geometry", self.saveGeometry())
        s.setValue("window/state", self.saveState())
        s.setValue("window/splitter", self.splitter.saveState())
        s.setValue("editor/word_wrap", self.act_word_wrap.isChecked())
        s.sync()

    def recent_files(self) -> List[str]:
        value = self.settings.value("files/recent", [])
        if isinstance(value, str):
            value = [value]
        return [p for p in (value or []) if p]

    def _add_recent(self, path: str) -> None:
        path = os.path.abspath(path)
        files = [p for p in self.recent_files() if p != path]
        self.settings.setValue("files/recent", [path] + files[: MAX_RECENT - 1])

    def _fill_recent_menu(self) -> None:
        self.recent_menu.clear()
        files = self.recent_files()
        for n, path in enumerate(files, 1):
            label = f"&{n % 10}  {os.path.basename(path)}"
            act = self.recent_menu.addAction(label)
            act.setStatusTip(path)
            act.setToolTip(path)
            act.setEnabled(os.path.exists(path))
            act.triggered.connect(lambda _c=False, p=path: self.open_file(p))
        if files:
            self.recent_menu.addSeparator()
            self.recent_menu.addAction(tr("&Clear List"), lambda: self.settings.setValue("files/recent", []))
        else:
            self.recent_menu.addAction(tr("(no recent files)")).setEnabled(False)

    def startup_mode(self) -> str:
        return next((m for m, a in self.act_startup.items() if a.isChecked()), "reopen")

    def open_startup_file(self) -> None:
        """What happens when the program starts without a file to open."""
        mode = self.startup_mode()
        last = next((p for p in self.recent_files()[:1]
                     if p.lower().endswith(OWN_EXTS) and os.path.exists(p)), None)
        if mode == "reopen" and last:
            self.load_path(last)
        elif mode == "ask" and last and self._ask_reopen(os.path.basename(last)):
            self.load_path(last)
        elif mode == "quickstart":
            choice = self._quick_start()
            if choice == "open":
                self.open_file()
            elif choice and choice != "new":
                self.load_path(choice)

    def _ask_reopen(self, name: str) -> bool:
        return popups.confirm(self, tr("Open the last file?"), tr("\"{name}\" was open when you last used {APP_NAME}.").format(name=name, APP_NAME=APP_NAME),
                              ok=tr("Open"), cancel=tr("Not Now"))

    def _quick_start(self) -> Optional[str]:
        """The Quick Start window: 'new', 'open', a file path, or None."""
        from PyQt5.QtWidgets import QCheckBox, QListWidget
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("{APP_NAME} - Quick Start").format(APP_NAME=APP_NAME))
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(tr("Open a recent file (double-click), or start something new:")))
        recent = QListWidget()
        for path in self.recent_files():
            if os.path.exists(path):
                recent.addItem(path)
        lay.addWidget(recent)
        result = {"choice": None}

        def done(choice):
            result["choice"] = choice
            dlg.accept()
        recent.itemActivated.connect(lambda it: done(it.text()))
        row = QDialogButtonBox()
        for label, choice in ((tr("&New File"), "new"), (tr("&Open..."), "open")):
            row.addButton(label, QDialogButtonBox.ActionRole).clicked.connect(
                lambda _c=False, c=choice: done(c))
        open_btn = row.addButton(tr("Open &Selected"), QDialogButtonBox.AcceptRole)
        open_btn.clicked.connect(lambda: recent.currentItem() and done(recent.currentItem().text()))
        row.addButton(QDialogButtonBox.Close).clicked.connect(dlg.reject)
        lay.addWidget(row)
        again = QCheckBox(tr("Show this window at startup"))
        again.setChecked(True)
        lay.addWidget(again)
        if recent.count():
            recent.setCurrentRow(0)
        dlg.resize(520, 320)
        dlg.exec_()
        if not again.isChecked():
            self.act_startup["reopen"].setChecked(True)
            self.settings.setValue("options/startup", "reopen")
        return result["choice"]

    # ===================================================== editor <-> tree

    def _commit_editor(self) -> None:
        """Copy the editor's text back into the node it belongs to."""
        item = self._editing_item
        if item is None:
            return
        item.cursor_pos = self.editor.textCursor().position()
        if self._editor_dirty:
            item.body = self.editor.toPlainText()
            item.html = self.editor.toHtml() if self.editor.rich else ""
            self._editor_dirty = False

    def _show_item(self, item: Optional[NoteItem]) -> None:
        self._loading = True
        try:
            self._editing_item = item
            self._editor_dirty = False
            if item is None:
                self.editor.clear()
                self.editor.setEnabled(False)
            else:
                self.editor.setEnabled(True)
                self.editor.set_rich(bool(item.html))
                if item.html:
                    self.editor.setHtml(item.html)
                else:
                    self.editor.setPlainText(item.body)
                cur = self.editor.textCursor()
                cur.setPosition(min(item.cursor_pos, self.editor.document().characterCount() - 1))
                self.editor.setTextCursor(cur)
                self.editor.ensureCursorVisible()
        finally:
            self._loading = False
        self._update_node_actions()

    def _on_current_changed(self, current, _previous) -> None:
        self._commit_editor()
        if current is not None and not self.tree.in_view(current):
            # Search, links and backlinks can lead outside the focused branch.
            self.set_tab_root(None)
        if 0 <= self.tabs.currentIndex() < len(self._views):
            self._views[self.tabs.currentIndex()]["current"] = current
        self._show_item(current)
        self.info_timer.start()

    def _on_text_changed(self) -> None:
        if not self._loading:
            self._editor_dirty = True
            self.setWindowModified(True)
        self.info_timer.start()

    def _on_item_renamed(self, item, _column) -> None:
        if self._loading:
            return
        title = " ".join(item.text(0).split())
        if not title:
            title = tr("Untitled")
        if title != item.text(0):
            self._loading = True
            item.setText(0, title)
            self._loading = False
        self.setWindowModified(True)
        self._update_tab_titles()
        self.info_timer.start()

    # ====================================================== crash recovery

    def setWindowModified(self, on: bool) -> None:
        super().setWindowModified(on)
        marker = getattr(self, "unsaved_button", None)
        if marker is not None:
            marker.setVisible(on)
        if on:
            self._recovery_dirty = True
            self._copy_dirty = True
        else:   # saved, or a new or freshly opened file: no recovery copy needed
            self._recovery_dirty = False
            self._drop_recovery()

    def _drop_recovery(self) -> None:
        recovery.remove(self._recovery_id)

    def _display_name(self) -> str:
        return os.path.basename(self.path) if self.path else (self.source_name or tr("Untitled"))

    def write_recovery(self) -> bool:
        """Keep a copy of unsaved changes, in case Twigpad or the computer
        stops before they are saved. Password-protected files stay encrypted."""
        if not (self._recovery_dirty and self.isWindowModified()):
            return False
        try:
            data = twig.serialize(self._current_document())
            recovery.write(self._recovery_id, data, self.path, self._display_name())
        except (OSError, ValueError):
            return False   # never interrupt work for this; try again next time
        self._recovery_dirty = False
        return True

    def check_recovery(self) -> bool:
        """At start: offer back the changes a crashed Twigpad did not save.
        Returns True when they were opened."""
        entries = recovery.pending()
        if not entries:
            return False
        entry = entries[0]
        when = QLocale().toString(QDateTime.fromString(entry.saved, Qt.ISODate), QLocale.ShortFormat)
        more = len(entries) - 1
        extra = (" " + tr("Other recovered copies kept for the next start: {n}.").format(n=more)) if more else ""
        answer = popups.show(
            self, popups.WARNING, tr("Recover unsaved changes?"),
            tr("{app} was closed unexpectedly while “{name}” had changes that were not saved. A copy from {when} was kept. Open it to check it, then save it.").format(app=APP_NAME, name=entry.name, when=when) + extra,
            (("discard", tr("Discard Changes"), popups.NORMAL), ("later", tr("Not Now"), popups.CANCEL),
             ("recover", tr("Recover"), popups.PRIMARY)), "recover")
        if answer == "discard":
            if popups.confirm(self, tr("Discard the unsaved changes?"),
                              tr("The recovered copy of \"{name}\" will be deleted.").format(name=entry.name),
                              ok=tr("Discard"), danger=True, kind=popups.WARNING, default_ok=False):
                recovery.remove(entry.id)
            return False
        if answer != "recover":
            return False
        return self.recover(entry)

    def recover(self, entry: "recovery.Entry") -> bool:
        doc = self._read_tree_file(entry.data_path)
        if doc is None:
            return False
        if not doc.top_nodes:
            doc.root.add_child(Node(NEW_FILE_TITLE))
        self._set_document(doc)
        original = entry.original if entry.original and os.path.isdir(os.path.dirname(entry.original)) else None
        self.path = original
        self.source_name = "" if original else entry.name
        self.encoding = "cp1252"
        self._watch(original)
        self.set_read_only(False)
        self.setWindowModified(True)
        self._update_title()
        self.write_recovery()          # this window's own copy, before the old one goes
        recovery.remove(entry.id)
        self.statusBar().showMessage(
            tr("Recovered the unsaved changes of {name}. Check them, then save.").format(name=entry.name), 10000)
        return True

    # ========================================================= tree undo

    @contextlib.contextmanager
    def tree_change(self, label: str):
        """Record a change to the tree so Undo can take it back. Nested
        changes are part of the outermost one."""
        if self._tree_recording or self._loading:
            yield
            return
        self._commit_editor()
        before = treeundo.Snapshot(self.tree)
        current = self.tree.currentItem()
        self._tree_recording = True
        try:
            yield
        finally:
            self._tree_recording = False
            change = treeundo.diff(label, before, treeundo.Snapshot(self.tree), current, self.tree.currentItem())
            if change:
                self.tree_history.push(change)
                self._update_undo_actions()

    def _undo_pane(self) -> str:
        """Which history Undo works on: the article's or the tree's."""
        focus = QApplication.focusWidget()
        if focus is self.editor:
            return "editor"
        if focus is self.tree or (focus is not None and self.tree.isAncestorOf(focus)):
            return "tree"
        return self._last_pane

    def _on_focus_changed(self, _old, new) -> None:
        if new is self.editor:
            self._last_pane = "editor"
        elif new is self.tree:
            self._last_pane = "tree"
        else:
            return
        self._update_undo_actions()

    def _update_undo_actions(self, *_args) -> None:
        if not hasattr(self, "tree_history"):
            return
        hist, ok = self.tree_history, not self.read_only
        undo_label, redo_label = hist.undo_label(), hist.redo_label()
        self.act_tree_undo.setText(tr("&Undo {label}").format(label=undo_label) if undo_label else tr("&Undo"))
        self.act_tree_redo.setText(tr("&Redo {label}").format(label=redo_label) if redo_label else tr("&Redo"))
        self.act_tree_undo.setEnabled(ok and hist.can_undo())
        self.act_tree_redo.setEnabled(ok and hist.can_redo())
        if self._undo_pane() == "tree":
            self.act_undo.setText(self.act_tree_undo.text())
            self.act_redo.setText(self.act_tree_redo.text())
            self.act_undo.setEnabled(self.act_tree_undo.isEnabled())
            self.act_redo.setEnabled(self.act_tree_redo.isEnabled())
        else:
            doc = self.editor.document()
            self.act_undo.setText(tr("&Undo Typing") if doc.isUndoAvailable() else tr("&Undo"))
            self.act_redo.setText(tr("&Redo Typing") if doc.isRedoAvailable() else tr("&Redo"))
            self.act_undo.setEnabled(ok and doc.isUndoAvailable())
            self.act_redo.setEnabled(ok and doc.isRedoAvailable())
        for act in (self.act_undo, self.act_redo, self.act_tree_undo, self.act_tree_redo):
            act.setToolTip(act.text().replace("&", ""))

    def undo(self) -> None:
        if self._undo_pane() == "tree":
            self.undo_tree()
        else:
            self.editor.undo()

    def redo(self) -> None:
        if self._undo_pane() == "tree":
            self.redo_tree()
        else:
            self.editor.redo()

    def undo_tree(self) -> bool:
        return self._step_tree(undo=True)

    def redo_tree(self) -> bool:
        return self._step_tree(undo=False)

    def _step_tree(self, undo: bool) -> bool:
        if not self._writable():
            return False
        if self.tree.state() == self.tree.EditingState:
            return False   # the rename box has its own Undo
        change = self.tree_history.take_undo() if undo else self.tree_history.take_redo()
        if change is None:
            self.statusBar().showMessage((tr("Nothing to undo in the tree.") if undo else tr("Nothing to redo in the tree.")), 3000)
            return False
        self._commit_editor()
        self._editing_item = None
        target = change.current[0 if undo else 1]
        self.tree.blockSignals(True)
        try:
            treeundo.apply(self.tree, change, undo)
            if target is None or not self.tree.contains(target):
                target = self.tree.currentItem() if self.tree.contains(self.tree.currentItem()) \
                    else self.tree.topLevelItem(0)
            self.tree.setCurrentItem(target)
        finally:
            self.tree.blockSignals(False)
        for view in self._views:   # tabs whose branch is gone show the whole tree
            if view["root"] is not None and not self.tree.contains(view["root"]):
                view["root"] = None
            if view["current"] is not None and not self.tree.contains(view["current"]):
                view["current"] = None
        if self.tree.hoisted is not None and not self.tree.contains(self.tree.hoisted):
            self.tree.hoist(None)
        else:
            self.tree._apply_hoist()
        if target is not None and not self.tree.in_view(target):
            self.set_tab_root(None)
        if 0 <= self.tabs.currentIndex() < len(self._views):
            self._views[self.tabs.currentIndex()]["current"] = target
        self._show_item(target)
        if target is not None:
            self.tree.scrollToItem(target)
        self._update_tab_titles()
        self.setWindowModified(True)
        self.info_timer.start()
        self._update_undo_actions()
        done = tr("Undone: {label}") if undo else tr("Redone: {label}")
        self.statusBar().showMessage(done.format(label=change.label), 3000)
        return True

    def _on_structure_changed(self) -> None:
        self.setWindowModified(True)
        self._update_tab_titles()
        self._update_node_actions()
        self.info_timer.start()

    def _update_node_actions(self) -> None:
        cur = self.tree.currentItem()
        has = cur is not None
        idx = self.tree.index_in_parent(cur) if has else 0
        siblings = (cur.parent() or self.tree.invisibleRootItem()).childCount() if has else 0
        top = self.tree.is_view_top(cur)
        rw = not self.read_only
        for act in (self.act_copy_node, self.act_copy_link, self.act_copy_name,
                    self.act_export_node, self.act_export_branch, self.act_html_node,
                    self.act_html_branch, self.act_export_tree, self.act_print, self.act_print_node,
                    self.act_expand_one, self.act_expand_branch, self.act_collapse_branch):
            act.setEnabled(has)
        for act in (self.act_add_child, self.act_rename, self.act_paste_child, self.act_paste_name):
            act.setEnabled(has and rw)
        # The single top node cannot get siblings, be removed or be moved.
        for act in (self.act_add_after, self.act_add_before, self.act_delete, self.act_cut_node,
                    self.act_paste_node):
            act.setEnabled(has and rw and not top)
        self.act_move_up.setEnabled(has and rw and idx > 0)
        self.act_move_down.setEnabled(has and rw and idx < siblings - 1)
        self.act_move_left.setEnabled(has and rw and not top and not self.tree.is_view_top(cur.parent()))
        self.act_move_right.setEnabled(has and rw and idx > 0)
        self.act_siblings_right.setEnabled(has and rw and not top and idx < siblings - 1)
        self.act_children_left.setEnabled(has and rw and not top and cur.childCount() > 0)
        self.act_prev_sibling.setEnabled(has and idx > 0)
        self.act_next_sibling.setEnabled(has and idx < siblings - 1)
        self.act_sort.setEnabled(has and rw and cur.childCount() > 1)
        self.act_sort_all.setEnabled(rw)
        self._look_menu.setEnabled(has and rw)
        self.act_remove_password.setEnabled(rw and self.crypto is not None)
        self.act_set_password.setEnabled(rw and twig.encryption_available())
        self.act_focus.setEnabled(has and not NoteTree.is_top(cur) and cur is not self.tree.hoisted)
        self.act_focus_out.setEnabled(self.tree.hoisted is not None)
        self.act_unfocus.setEnabled(self.tree.hoisted is not None)
        self.act_new_tab.setEnabled(has)
        self.act_close_tab.setEnabled(self.tabs.count() > 1)
        n = len(self.tree.all_items())
        self.nodes_label.setText(" " + ntr("{n} node", "{n} nodes", n).format(n=n) + " ")

    def _update_cursor_label(self) -> None:
        c = self.editor.textCursor()
        self.cursor_label.setText(" " + tr("Ln {line}, Col {column}").format(line=c.blockNumber() + 1, column=c.positionInBlock() + 1) + " ")

    # =========================================================== node ops

    def _start_rename(self, item: NoteItem) -> None:
        self.tree.scrollToItem(item)
        self.tree.editItem(item, 0)

    def _top_say(self, top: str, focused: str) -> str:
        """The message about the top node, or about the focused branch's node."""
        return focused if self.tree.hoisted is not None else top

    def add_node_after(self) -> None:
        self._add_sibling(after=True)

    def add_node_before(self) -> None:
        self._add_sibling(after=False)

    def _add_sibling(self, after: bool) -> None:
        item = self.tree.add_sibling(after=after)
        if item is None:
            self.statusBar().showMessage(
                self._top_say(tr("The top node can't have nodes next to it. Use Ins to add a child node."), tr("The focused node can't have nodes next to it. Use Ins to add a child node.")), 5000)
        else:
            self._start_rename(item)

    def add_child_node(self) -> None:
        self._start_rename(self.tree.add_child())

    def rename_node(self) -> None:
        item = self.tree.currentItem()
        if item is not None:
            self._start_rename(item)

    def delete_node(self, confirm: bool = True) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        if self.tree.is_view_top(item):
            self.statusBar().showMessage(self._top_say(tr("The top node can't be deleted."), tr("The focused node can't be deleted.")), 4000)
            return
        if confirm:
            inner = len(NoteTree.all_items_under(item)) - 1
            extra = (" " + ntr("It contains {n} other node, which will also be deleted.",
                               "It contains {n} other nodes, which will also be deleted.", inner).format(n=inner)
                     ) if inner else ""
            if not popups.confirm(self, tr("Delete \"{title}\"?").format(title=item.title),
                                  tr("The node and its article will be deleted.") + extra + " " +
                                  tr("You can bring it back with Undo (Ctrl+Z in the tree)."),
                                  ok=tr("Delete"), danger=True, kind=popups.WARNING, default_ok=False):
                return
        self._remove(item)

    def _remove(self, item: NoteItem, cut: bool = False) -> None:
        label = tr("Cut {name}") if cut else tr("Delete {name}")
        with self.tree_change(label.format(name=short(item.title))):   # keeps the article's latest text
            if item is self._editing_item or NoteTree.is_ancestor(item, self._editing_item):
                self._editing_item = None
            self.tree.remove_item(item)
            if self.tree.currentItem() is None:
                self._show_item(None)

    def copy_node(self) -> bool:
        item = self.tree.currentItem()
        if item is None:
            return False
        self._commit_editor()
        node = NoteTree.item_to_node(item)
        doc = Document()
        doc.root.add_child(node)
        doc.images = self.editor.images
        mime = QMimeData()
        mime.setData(NODE_MIME, twig.to_json(doc))
        mime.setText(export.outline_text([node], numbered=False))
        QApplication.clipboard().setMimeData(mime)
        n = node.count()
        self.statusBar().showMessage(ntr("Copied {n} node.", "Copied {n} nodes.", n).format(n=n), 4000)
        return True

    def cut_node(self) -> None:
        item = self.tree.currentItem()
        if self.tree.is_view_top(item):
            self.statusBar().showMessage(self._top_say(tr("The top node can't be cut; use Copy instead."), tr("The focused node can't be cut; use Copy instead.")), 4000)
            return
        if item is not None and self.copy_node():
            self._remove(item, cut=True)

    def copy_node_link(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        address = links.node_address(self.tree.title_path(item))
        QApplication.clipboard().setText(tr("[{address}]").format(address=address))
        self.statusBar().showMessage(tr("Copied link: [{address}]").format(address=address), 5000)

    def _clipboard_nodes(self) -> List[Node]:
        mime = QApplication.clipboard().mimeData()
        if mime is None:
            return []
        if mime.hasFormat(NODE_MIME):
            try:
                doc = twig.from_json(bytes(mime.data(NODE_MIME)))
            except twig.TwigFormatError:
                return []
            for name, data in doc.images.items():
                self.editor.images.setdefault(name, data)
            return doc.top_nodes
        if mime.hasText():
            text = mime.text()
            if hjt.looks_like_hjt(text):
                try:
                    return hjt.parse(text).top_nodes
                except hjt.HjtFormatError:
                    pass
            if text.strip():
                # Plain text becomes a new node titled by its first line.
                title = next(line.strip() for line in text.splitlines() if line.strip())
                return [Node(title[:80], text)]
        return []

    def paste_node(self, as_child: bool = False) -> None:
        if not self._writable():
            return
        nodes = self._clipboard_nodes()
        if not nodes:
            self.statusBar().showMessage(tr("Nothing to paste."), 3000)
            return
        with self.tree_change(tr("Paste")):
            self._insert_under_current(nodes, as_child)

    def _insert_under_current(self, nodes: List[Node], as_child: bool = True) -> None:
        """Insert inside the selected node, or below it. Never creates a
        second top node: next to the top node means inside it."""
        cur = self.tree.currentItem() or self.tree.topLevelItem(0)
        if cur is None:  # empty tree: the first node becomes the top node
            if len(nodes) > 1:
                wrapper = Node(tr("Notes"))
                for n in nodes:
                    wrapper.add_child(n)
                nodes = [wrapper]
            self.tree.insert_nodes(nodes, None, 0)
        elif as_child or self.tree.is_view_top(cur):
            self.tree.insert_nodes(nodes, cur, cur.childCount())
        else:
            self.tree.insert_nodes(nodes, cur.parent(), self.tree.index_in_parent(cur) + 1)

    def sort_children(self) -> None:
        cur = self.tree.currentItem()
        if cur is not None and self.tree.sort_children(cur):
            cur.setExpanded(True)

    def sort_whole_tree(self) -> None:
        if not self._writable():
            return
        with self.tree_change(tr("Sort Whole Tree")):
            for i in range(self.tree.topLevelItemCount()):
                self.tree.sort_children(self.tree.topLevelItem(i), recursive=True)

    def move_next_siblings_right(self) -> int:
        if not self._writable():
            return 0
        n = self.tree.move_next_siblings_right()
        if n:
            self.statusBar().showMessage(ntr("Moved {n} node inside the selected node.", "Moved {n} nodes inside the selected node.", n).format(n=n), 4000)
        return n

    def move_children_left(self) -> int:
        if not self._writable():
            return 0
        if self.tree.is_view_top(self.tree.currentItem()):
            self.statusBar().showMessage(self._top_say(tr("The nodes inside the top node can't move out of it."), tr("The nodes inside the focused node can't move out of it.")), 4000)
            return 0
        n = self.tree.move_children_left()
        if n:
            self.statusBar().showMessage(ntr("Moved {n} node out one level.", "Moved {n} nodes out one level.", n).format(n=n), 4000)
        return n

    def copy_node_name(self) -> None:
        item = self.tree.currentItem()
        if item is not None:
            QApplication.clipboard().setText(item.title)
            self.statusBar().showMessage(tr("Copied node name: {title}").format(title=item.title), 4000)

    def paste_node_name(self) -> bool:
        item = self.tree.currentItem()
        if item is None or not self._writable():
            return False
        text = QApplication.clipboard().text()
        title = next((" ".join(line.split()) for line in text.splitlines() if line.strip()), "")
        if not title:
            self.statusBar().showMessage(tr("There is no text on the clipboard."), 3000)
            return False
        with self.tree_change(tr("Paste Node Name")):
            item.setText(0, title[:200])
        return True

    def expand_branch(self, expanded: bool, all_levels: bool) -> None:
        item = self.tree.currentItem()
        if item is not None:
            NoteTree.set_branch_expanded(item, expanded, all_levels)
            self.tree.scrollToItem(item)

    def switch_pane(self) -> None:
        if self.view_mode != "both":
            return
        if self.tree.hasFocus() and self.editor.isEnabled():
            self.editor.setFocus()
        else:
            self.tree.setFocus()

    # ====================================================== view & modes

    def set_view_mode(self, mode: str) -> None:
        """'both' panes, the 'tree' only, or the 'article' only."""
        self.view_mode = mode
        self.act_view_modes[mode].setChecked(True)
        self.tree.setVisible(mode != "article")
        self.editor.setVisible(mode != "tree")
        if mode == "article":
            self.editor.setFocus()
        elif mode == "tree":
            self.tree.setFocus()
        self.settings.setValue("view/mode", mode)

    def _writable(self) -> bool:
        if self.read_only:
            self.statusBar().showMessage(tr("The file is read only (File > Read Only)."), 4000)
            return False
        return True

    def set_read_only(self, on: bool) -> None:
        """Protect the open file: nothing can be changed until it is turned off."""
        self.read_only = on
        if self.act_read_only.isChecked() != on:
            self.act_read_only.blockSignals(True)
            self.act_read_only.setChecked(on)
            self.act_read_only.blockSignals(False)
        self.editor.setReadOnly(on)
        self.tree.setDragDropMode(QAbstractItemView.NoDragDrop if on else QAbstractItemView.InternalMove)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers if on else NoteTree.EDIT_TRIGGERS)
        for act in (self.act_save, self.act_paste, self.act_paste_plain, self.act_sort_az, self.act_sort_za,
                    self.act_date, self.act_time, self.act_datetime,
                    self.act_link_file, self.act_link_folder, self.act_insert_file, self.act_replace,
                    self.act_upper, self.act_lower, self.act_strip, self.act_strip_returns,
                    self.act_import_tree, self.act_import_text, self.act_import_csv,
                    self.act_set_password, self.act_remove_password, self.act_color_custom,
                    *self.rich_actions, *self.act_icons.values(), *self.act_colors.values()):
            act.setEnabled(not on)
        self._update_undo_actions()
        self.act_cut.setEnabled(not on)
        self.act_delete_text.setEnabled(not on)
        self.act_replace_article.setEnabled(not on)
        self.read_only_label.setVisible(on)
        if self._find_dialog is not None and on and self._find_dialog.btn_replace.isVisible():
            self._find_dialog.show_dialog(False)
        self._update_node_actions()

    def minimize_to_tray(self) -> None:
        """Hide the window to the system tray (or just minimize when there is no tray)."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.showMinimized()
            return
        if self._tray is None:
            self._tray = QSystemTrayIcon(icons.app_icon(), self)
            self._tray.setToolTip(APP_NAME)
            menu = QMenu(self)
            menu.addAction(tr("&Show {APP_NAME}").format(APP_NAME=APP_NAME), self.restore_from_tray)
            menu.addSeparator()
            menu.addAction(tr("E&xit"), lambda: (self.restore_from_tray(), self.close()))
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()
        self.hide()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.restore_from_tray()

    def restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if self._tray is not None:
            self._tray.hide()

    # ===================================================== automatic paste

    def set_auto_paste(self, on: bool) -> None:
        # Start from what is on the clipboard now, so only new copies are added.
        self._last_auto_paste = QApplication.clipboard().text() if on else ""
        if on:
            self.statusBar().showMessage(
                tr("Automatic Paste is on: text you copy in other programs is added to this article."), 6000)

    def _clipboard_is_ours(self) -> bool:
        return QApplication.clipboard().ownsClipboard()

    def _on_clipboard_changed(self) -> None:
        if not self.act_auto_paste.isChecked() or self.read_only or not self.editor.isEnabled():
            return
        if self._clipboard_is_ours():
            return  # copied inside Twigpad
        text = QApplication.clipboard().text()
        if not text or text == self._last_auto_paste:
            return
        self._last_auto_paste = text
        self.auto_paste(text)

    def auto_paste(self, text: str) -> None:
        """Add ``text`` at the end of the current article, on its own lines."""
        cursor = QTextCursor(self.editor.document())
        cursor.movePosition(QTextCursor.End)
        existing = self.editor.toPlainText()
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        cursor.insertText(prefix + text.replace("\r\n", "\n").rstrip("\n") + "\n")
        self.editor.setTextCursor(cursor)
        self.editor.ensureCursorVisible()

    # ====================================================== focus and tabs
    # Each tab is a view of the same tree, optionally focused on one branch.

    def _on_tab_moved(self, old: int, new: int) -> None:
        self._views.insert(new, self._views.pop(old))

    def _on_panel_visibility(self, visible: bool) -> None:
        if visible:
            self.info_timer.start()

    def _on_file_changed(self, _path: str) -> None:
        # Let the other program finish writing before looking.
        self.disk_timer.start()

    def _reset_tabs(self) -> None:
        self.tabs.blockSignals(True)
        while self.tabs.count():
            self.tabs.removeTab(0)
        self._views = [{"root": None, "current": self.tree.currentItem()}]
        self.tabs.addTab("")
        self.tabs.setCurrentIndex(0)
        self.tabs.blockSignals(False)
        self.tree.hoist(None)
        self._update_tab_titles()

    def _tab_title(self, view: dict) -> str:
        root = view["root"]
        if root is not None:
            return root.title
        top = self.tree.topLevelItem(0)
        return top.title if top is not None else tr("Notes")

    def _update_tab_titles(self) -> None:
        for i, view in enumerate(self._views):
            if view["root"] is not None and not self.tree.contains(view["root"]):
                view["root"] = None
            self.tabs.setTabText(i, self._tab_title(view))
            self.tabs.setTabToolTip(i, " / ".join(self.tree.title_path(view["root"]))
                                    if view["root"] is not None else tr("Whole tree"))
        self.tabs.setVisible(self.tabs.count() > 1)
        if self.tree.hoisted is None and self._views and \
                self._views[self.tabs.currentIndex()]["root"] is None:
            return
        cur = self._views[self.tabs.currentIndex()]["root"] if self._views else None
        if cur is not self.tree.hoisted:
            self.tree.hoist(cur)

    def _on_tab_changed(self, index: int) -> None:
        if not (0 <= index < len(self._views)):
            return
        view = self._views[index]
        current = view["current"]   # read first: focusing may move the selection
        if view["root"] is not None and not self.tree.contains(view["root"]):
            view["root"] = None
        self.tree.hoist(view["root"])
        if current is not None and self.tree.contains(current) and self.tree.in_view(current):
            self.tree.setCurrentItem(current)
        elif view["root"] is not None:
            self.tree.setCurrentItem(view["root"])
        self.tree.scrollToItem(self.tree.currentItem())
        self._update_node_actions()

    def set_tab_root(self, item: Optional[NoteItem]) -> None:
        """Focus the current tab on ``item``'s branch (None = whole tree)."""
        if item is not None and item.parent() is None:
            item = None
        index = self.tabs.currentIndex()
        if 0 <= index < len(self._views):
            self._views[index]["root"] = item
        self.tree.hoist(item)
        self._update_tab_titles()
        self._update_node_actions()

    def focus_branch(self) -> None:
        item = self.tree.currentItem()
        if item is not None:
            self.set_tab_root(item)
            self.tree.setFocus()

    def focus_out(self) -> None:
        root = self.tree.hoisted
        if root is not None:
            self.set_tab_root(root.parent())
            self.tree.setCurrentItem(root)
            self.tree.scrollToItem(root)

    def open_branch_tab(self, item: Optional[NoteItem] = None) -> None:
        item = item or self.tree.currentItem()
        if item is None:
            return
        root = None if item.parent() is None else item
        self._views.append({"root": root, "current": item})
        index = self.tabs.addTab(self._tab_title(self._views[-1]))
        self._update_tab_titles()
        self.tabs.setCurrentIndex(index)

    def close_tab(self, index: int) -> None:
        if self.tabs.count() <= 1 or not (0 <= index < len(self._views)):
            return
        self._views.pop(index)
        self.tabs.removeTab(index)   # emits currentChanged for the new tab
        self._update_tab_titles()
        self._update_node_actions()

    def _step_tab(self, step: int) -> None:
        if self.tabs.count() > 1:
            self.tabs.setCurrentIndex((self.tabs.currentIndex() + step) % self.tabs.count())

    def go_to_note(self, item) -> None:
        if self.tree.contains(item):
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)

    # ============================================ backlinks, tags, word count

    def _body(self, item) -> str:
        """An article's text, including unsaved typing in the editor."""
        if item is self._editing_item and self._editor_dirty:
            return self.editor.toPlainText()
        return item.body

    def _describe(self, item):
        return item.title, " / ".join(self.tree.title_path(item))

    def backlinks(self, target) -> List[NoteItem]:
        """Notes whose article has a [node://...] link that leads to ``target``."""
        roots = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        title_of = lambda it: it.text(0)  # noqa: E731
        children_of = lambda it: [it.child(i) for i in range(it.childCount())]  # noqa: E731
        out = []
        for item in self.tree.all_items():
            body = self._body(item)
            if "node:" not in body.lower():
                continue
            for _s, _e, link in links.iter_links(body):
                kind, path = links.classify(link)
                if kind == links.NODE and links.resolve_node(roots, path, title_of, children_of) is target:
                    if item is not target:
                        out.append(item)
                    break
        return out

    def refresh_info(self) -> None:
        self._update_word_label()
        if self.backlinks_panel.isVisibleTo(self):
            cur = self.tree.currentItem()
            notes = self.backlinks(cur) if cur is not None else []
            self.backlinks_panel.show_links(cur.title if cur is not None else "",
                                            [(n, *self._describe(n)) for n in notes])
        if self.tags_panel.isVisibleTo(self):
            groups = tags.collect((it, it.title + "\n" + self._body(it)) for it in self.tree.all_items())
            self.tags_panel.set_tags(groups, self._describe)

    @staticmethod
    def count_words(text: str) -> int:
        return len(text.split())

    def _update_word_label(self) -> None:
        if not self.editor.isEnabled():
            self.words_label.setText("")
            return
        total = self.count_words(self.editor.toPlainText())
        cursor = self.editor.textCursor()
        if cursor.hasSelection():
            n = self.count_words(cursor.selectedText().replace(" ", "\n"))
            self.words_label.setText(" " + tr("{n} of {total} words").format(n=n, total=total) + " ")
        else:
            self.words_label.setText(" " + ntr("{n} word", "{n} words", total).format(n=total) + " ")

    def word_counts(self) -> List[tuple]:
        """Rows of (what, words, characters, nodes) for the Word Count window."""
        rows = []
        cursor = self.editor.textCursor()
        if cursor.hasSelection():
            sel = cursor.selectedText().replace(" ", "\n")
            rows.append((tr("Selection"), self.count_words(sel), len(sel), None))
        cur = self.tree.currentItem()
        if cur is not None:
            body = self._body(cur)
            rows.append((tr("This note"), self.count_words(body), len(body), 1))
            items = NoteTree.all_items_under(cur)
            texts = [it.title + "\n" + self._body(it) for it in items]
            rows.append((tr("This note and its subnotes"), sum(self.count_words(t) for t in texts),
                         sum(len(self._body(it)) for it in items), len(items)))
        items = self.tree.all_items()
        rows.append((tr("Whole file"), sum(self.count_words(it.title + "\n" + self._body(it)) for it in items),
                     sum(len(self._body(it)) for it in items), len(items)))
        return rows

    def show_word_count(self) -> None:
        loc = QLocale()
        cells = "".join(
            f"<tr><td>{what}</td><td align='right'>{loc.toString(w)}</td>"
            f"<td align='right'>{loc.toString(c)}</td>"
            f"<td align='right'>{'' if n is None else loc.toString(n)}</td></tr>"
            for what, w, c, n in self.word_counts())
        popups.info(
            self, tr("Word Count"),
            ("<table cellspacing='0' cellpadding='4'><tr><th></th><th align='right'>{}</th><th align='right'>{}</th>"
             "<th align='right'>{}</th></tr>{}</table><p><small>{}</small></p>").format(
                tr("Words"), tr("Characters"), tr("Notes"), cells,
                tr("Totals for several notes include the note titles.")), rich=True)

    # ===================================================== changed on disk

    @staticmethod
    def _stamp(path: Optional[str]):
        try:
            st = os.stat(path)
        except (OSError, TypeError):
            return None
        return st.st_mtime_ns, st.st_size

    def _watch(self, path: Optional[str]) -> None:
        if self.watcher.files():
            self.watcher.removePaths(self.watcher.files())
        self._disk_stamp = self._stamp(path) if path else None
        if path and os.path.exists(path):
            self.watcher.addPath(path)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self.disk_timer.start()
        elif (event.type() == QEvent.WindowStateChange and self.isMinimized()
              and self.act_tray_minimize.isChecked() and QSystemTrayIcon.isSystemTrayAvailable()):
            QTimer.singleShot(0, self.minimize_to_tray)

    def check_disk(self) -> None:
        """Ask what to do when another program changed or removed the open file."""
        path = self.path
        if not path or self._checking_disk or self._disk_stamp is None:
            return
        now = self._stamp(path)
        if now == self._disk_stamp:
            if path not in self.watcher.files():   # replaced by a rename: watch the new file
                self.watcher.addPath(path)
            return
        self._checking_disk = True
        try:
            name = os.path.basename(path)
            if now is None:
                self._disk_stamp = None
                self.setWindowModified(True)
                self.statusBar().showMessage(
                    tr("\"{name}\" was deleted or moved by another program. Save writes it again.").format(name=name), 15000)
                return
            if self._ask_reload(name, self.isWindowModified()):
                self.load_path(path)
            else:
                self._disk_stamp = now   # keep this version; Save overwrites the other one
                self.setWindowModified(True)
                if path not in self.watcher.files():
                    self.watcher.addPath(path)
        finally:
            self._checking_disk = False

    def _ask_reload(self, name: str, modified: bool) -> bool:
        extra = (" " + tr("Your unsaved changes here will be lost.")) if modified else ""
        return popups.confirm(self, tr("\"{name}\" was changed by another program").format(name=name),
                              tr("Reload it to see the other program's changes?") + extra,
                              ok=tr("Reload"), cancel=tr("Keep Mine"), danger=modified, default_ok=not modified)

    def _confirm_overwrite(self, name: str) -> bool:
        return popups.confirm(self, tr("Replace the other program's changes?"),
                              tr("\"{name}\" was changed by another program after you opened it. Saving now replaces those changes.").format(name=name),
                              ok=tr("Save Anyway"), danger=True, kind=popups.WARNING, default_ok=False)

    # ======================================================= spell checking

    def set_spell_check(self, on: bool) -> None:
        self.settings.setValue("spell/on", on)
        self._load_speller()

    def set_spell_language(self, code: str) -> None:
        self._spell_language = code
        self.settings.setValue("spell/language", code)
        self._load_speller()

    def _fill_spell_languages(self) -> None:
        """The Spelling Language menu: installed dictionaries, then Download."""
        for act in self.act_spell_langs.values():
            self.spell_group.removeAction(act)
            act.deleteLater()
        self.act_spell_langs = {}
        menu = self.spell_lang_menu
        menu.clear()
        langs = spell.available_languages()
        for code in sorted(langs, key=lambda c: spell.language_name(c).casefold()):
            act = QAction(spell.language_name(code), self, checkable=True)
            act.setToolTip(code)
            act.triggered.connect(lambda _c=False, c=code: self.set_spell_language(c))
            self.spell_group.addAction(act)
            menu.addAction(act)
            self.act_spell_langs[code] = act
        if langs:
            menu.addSeparator()
        menu.addAction(self.act_download_langs)
        current = getattr(self, "_spell_language", "")
        if current in self.act_spell_langs:
            self.act_spell_langs[current].setChecked(True)
        ok = bool(langs) and spell.library_available()
        self.act_spell.setEnabled(ok)
        self.act_spell.setStatusTip(tr("Underline misspelled words in articles") if ok else
                                    tr("Spell checking needs the Hunspell library and a dictionary "
                                       "(Options → Spelling Language → Download Languages)"))

    def refresh_spell_languages(self, select: Optional[str] = None) -> None:
        """After a dictionary was downloaded or removed."""
        langs = spell.available_languages()
        if select and select in langs:
            self._spell_language = select
            self.settings.setValue("spell/language", select)
            self.settings.setValue("spell/on", True)
        elif self._spell_language not in langs:
            self._spell_language = spell.best_language(QLocale().name(), langs) or ""
        self._fill_spell_languages()
        if select and select in langs:
            self.act_spell.setChecked(True)
        self._load_speller()

    def show_dictionaries(self) -> None:
        from .dictionaries import DictionaryDialog
        DictionaryDialog(self).exec_()

    def _load_speller(self) -> None:
        self.speller = None
        lang = getattr(self, "_spell_language", "")
        if self.act_spell.isChecked() and lang:
            path = spell.available_languages().get(lang)
            try:
                self.speller = spell.get_speller(path) if path else None
            except OSError as exc:
                self.statusBar().showMessage(str(exc), 8000)
            if self.speller is not None:
                words = self.settings.value("spell/words", [])
                for word in ([words] if isinstance(words, str) else (words or [])):
                    self.speller.add(word)
        self.link_highlighter.set_speller(self.speller)

    def add_to_dictionary(self, word: str) -> None:
        words = self.settings.value("spell/words", [])
        words = [words] if isinstance(words, str) else list(words or [])
        if word not in words:
            words.append(word)
            self.settings.setValue("spell/words", sorted(words, key=str.casefold))
        if self.speller is not None:
            self.speller.add(word)
            self.link_highlighter.rehighlight()

    def _word_at(self, cursor):
        """(word, start, end) under ``cursor`` in Qt positions, or None."""
        block = cursor.block()
        text = block.text()
        pos = search.from_qt(text, cursor.positionInBlock())
        for m in spell.WORD_RE.finditer(text):
            if m.start() <= pos <= m.end():
                base = block.position()
                return m.group(), base + search.to_qt(text, m.start()), base + search.to_qt(text, m.end())
        return None

    def _editor_menu(self, pos) -> None:
        menu = self.editor.createStandardContextMenu(pos)
        first = menu.actions()[0] if menu.actions() else None
        cursor = self.editor.cursorForPosition(pos)
        extra = []
        link = self.link_at_cursor(cursor)
        if link:
            act = QAction(tr("Open Link"), menu)
            act.triggered.connect(lambda _c=False, ln=link: self.follow_link(ln))
            extra.append(act)
        found = self._word_at(cursor) if self.speller is not None and not self.read_only else None
        if found and not self.speller.check(found[0]) and not found[0].isupper():
            word, start, end = found
            suggestions = self.speller.suggest(word)
            for s in suggestions:
                act = QAction(s, menu)
                font = act.font()
                font.setBold(True)
                act.setFont(font)
                act.triggered.connect(lambda _c=False, s=s, a=start, b=end: self._replace_word(a, b, s))
                extra.append(act)
            if not suggestions:
                none = QAction(tr("(no suggestions)"), menu)
                none.setEnabled(False)
                extra.append(none)
            add = QAction(tr("Add “{word}” to Dictionary").format(word=word), menu)
            add.triggered.connect(lambda _c=False, w=word: self.add_to_dictionary(w))
            extra.append(add)
        if extra:
            menu.insertActions(first, extra)
            menu.insertSeparator(first)
        writable = self.editor.isEnabled() and not self.read_only
        if writable:
            # "Paste as Plain Text" right under Qt's own Paste.
            paste = next((a for a in menu.actions() if a.objectName() == "edit-paste"), None)
            after = menu.actions()[menu.actions().index(paste) + 1] if paste in menu.actions()[:-1] else None
            menu.insertAction(after, self.act_paste_plain)
        if writable and self.editor.textCursor().hasSelection():
            menu.addSeparator()
            self.act_mark.setIcon(self._swatch(self.marker_color()))
            menu.addAction(self.act_mark)
            if self._selection_has_highlight():
                menu.addAction(self.act_unmark)
            if self._selected_blocks(quiet=True):
                menu.addActions([self.act_sort_az, self.act_sort_za])
        menu.addSeparator()
        menu.addActions([self.act_find, self.act_find_next])
        nav = menu.addMenu(tr("&Navigate"))
        nav.addActions([self.act_goto_start, self.act_goto_end, self.act_follow_link])
        menu.exec_(self.editor.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _replace_word(self, start: int, end: int, text: str) -> None:
        cursor = self.editor.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.KeepAnchor)
        cursor.insertText(text)
        self.editor.setTextCursor(cursor)

    # ======================================================= formatted text
    # A note becomes "formatted" the first time a formatting command is used
    # (or a picture is pasted). Formatted notes are kept in .twig files.

    def make_rich(self) -> None:
        if self.editor.rich or not self.editor.isEnabled():
            return
        self.editor.set_rich(True)
        self._editor_dirty = True
        self.setWindowModified(True)
        if self.path and self.path.lower().endswith(".hjt") and self._plain_ok_path != self.path:
            self.statusBar().showMessage(
                tr("This note now has formatting, which is kept in .twig files. Save will ask."), 8000)

    def _rich_ready(self) -> bool:
        if not self.editor.isEnabled() or not self._writable():
            return False
        self.make_rich()
        return True

    def _merge(self, fmt: QTextCharFormat) -> None:
        self.editor.mergeCurrentCharFormat(fmt)
        self.editor.setFocus()

    def toggle_char(self, what: str) -> None:
        if not self._rich_ready():
            return
        cur = self.editor.currentCharFormat()
        fmt = QTextCharFormat()
        if what == "bold":
            fmt.setFontWeight(QFont.Normal if cur.fontWeight() > QFont.Normal else QFont.Bold)
        elif what == "italic":
            fmt.setFontItalic(not cur.fontItalic())
        elif what == "underline":
            fmt.setFontUnderline(not cur.fontUnderline())
        elif what == "strike":
            fmt.setFontStrikeOut(not cur.fontStrikeOut())
        self._merge(fmt)

    def _pick_color(self, initial: QColor, title: str = "") -> QColor:
        return QColorDialog.getColor(initial, self, title or tr("Colour"))

    def choose_color(self, background: bool) -> None:
        if not self._rich_ready():
            return
        cur = self.editor.currentCharFormat()
        initial = cur.background().color() if background else cur.foreground().color()
        color = self._pick_color(initial, tr("Highlight Colour") if background else tr("Text Colour"))
        if color.isValid():
            fmt = QTextCharFormat()
            if background:
                fmt.setBackground(color)
                self.settings.setValue("format/marker_color", color.name())   # used by Highlight
            else:
                fmt.setForeground(color)
            self._merge(fmt)

    def choose_char_font(self) -> None:
        if not self._rich_ready():
            return
        font, ok = QFontDialog.getFont(self.editor.currentFont(), self, tr("Font"))
        if ok:
            fmt = QTextCharFormat()
            fmt.setFont(font)
            self._merge(fmt)

    def _base_size(self) -> float:
        size = self.editor.font().pointSizeF()
        return size if size > 0 else 10.0

    def change_size(self, delta: float) -> None:
        if not self._rich_ready():
            return
        size = self.editor.currentCharFormat().fontPointSize() or self._base_size()
        fmt = QTextCharFormat()
        fmt.setFontPointSize(max(6.0, size + delta))
        self._merge(fmt)

    def set_heading(self, level: int) -> None:
        """0 = normal text, 1-3 = headings, for the paragraphs of the selection."""
        if not self._rich_ready():
            return
        cursor = self.editor.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        cursor.beginEditBlock()
        block_fmt = QTextBlockFormat()
        block_fmt.setHeadingLevel(level)
        cursor.mergeBlockFormat(block_fmt)
        cursor.setPosition(self.editor.document().findBlock(start).position())
        last = self.editor.document().findBlock(end)
        cursor.setPosition(last.position() + last.length() - 1, QTextCursor.KeepAnchor)
        fmt = heading_format(level, self._base_size())
        cursor.mergeCharFormat(fmt)
        cursor.endEditBlock()
        if not self.editor.textCursor().hasSelection():
            self.editor.mergeCurrentCharFormat(fmt)   # also for what is typed next
        self.editor.setFocus()

    def toggle_list(self, style) -> None:
        if not self._rich_ready():
            return
        cursor = self.editor.textCursor()
        current = cursor.currentList()
        cursor.beginEditBlock()
        if current is not None and current.format().style() == style:
            doc = self.editor.document()
            block = doc.findBlock(cursor.selectionStart())
            last = doc.findBlock(cursor.selectionEnd())
            while block.isValid():
                if block.textList() is not None:
                    block.textList().remove(block)
                    fmt = block.blockFormat()
                    fmt.setIndent(0)
                    QTextCursor(block).setBlockFormat(fmt)
                if block == last:
                    break
                block = block.next()
        elif current is not None:
            fmt = current.format()
            fmt.setStyle(style)
            current.setFormat(fmt)
        else:
            cursor.createList(style)
        cursor.endEditBlock()
        self.editor.setFocus()

    def set_alignment(self, flag) -> None:
        if self._rich_ready():
            self.editor.setAlignment(flag)

    def insert_image_file(self, path: Optional[str] = None) -> bool:
        if not self.editor.isEnabled() or not self._writable():
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, tr("Insert Picture"), self._last_dir(), image_filters())
            if not path:
                return False
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            popups.error(self, tr("Could not read the picture"), path, details=str(exc))
            return False
        self.make_rich()
        if not self.editor.insert_image(data):
            popups.warning(self, tr("Not a picture"), tr("\"{name}\" is not a picture {APP_NAME} can show.").format(name=os.path.basename(path), APP_NAME=APP_NAME))
            return False
        self.editor.setFocus()
        return True

    def _ask_table_size(self):
        from PyQt5.QtWidgets import QSpinBox
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("Insert Table"))
        rows, cols = QSpinBox(), QSpinBox()
        for box, value in ((rows, 3), (cols, 3)):
            box.setRange(1, 50)
            box.setValue(value)
        form = QFormLayout(dlg)
        form.addRow("&Rows:", rows)
        form.addRow("&Columns:", cols)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        return (rows.value(), cols.value()) if dlg.exec_() == QDialog.Accepted else None

    def insert_table(self, rows: Optional[int] = None, cols: Optional[int] = None) -> bool:
        if not self._rich_ready():
            return False
        if rows is None or cols is None:
            size = self._ask_table_size()
            if size is None:
                return False
            rows, cols = size
        fmt = QTextTableFormat()
        fmt.setBorder(1)
        fmt.setBorderBrush(QColor("#9a9a9a"))
        fmt.setCellPadding(4)
        fmt.setCellSpacing(0)
        if hasattr(fmt, "setBorderCollapse"):
            fmt.setBorderCollapse(True)
        fmt.setWidth(QTextLength(QTextLength.PercentageLength, 100))
        cursor = self.editor.textCursor()
        cursor.insertTable(rows, cols, fmt)   # leaves the cursor in the first cell
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()
        return True

    def table_edit(self, op: str) -> bool:
        if not self._rich_ready():
            return False
        cursor = self.editor.textCursor()
        table = cursor.currentTable()
        if table is None:
            self.statusBar().showMessage(tr("Put the cursor in a table first."), 4000)
            return False
        cell = table.cellAt(cursor)
        row, col = cell.row(), cell.column()
        if op == "row":
            table.insertRows(row + 1, 1)
        elif op == "col":
            table.insertColumns(col + 1, 1)
        elif op == "del-row":
            if table.rows() == 1:
                table.removeColumns(0, table.columns())   # last row: remove the table
            else:
                table.removeRows(row, 1)
        elif op == "del-col":
            if table.columns() == 1:
                table.removeRows(0, table.rows())
            else:
                table.removeColumns(col, 1)
        return True

    def insert_rule(self) -> None:
        if self._rich_ready():
            cursor = self.editor.textCursor()
            cursor.insertHtml("<hr>")
            cursor.insertBlock()

    def _fragments(self, start: int, end: int):
        """(start, end, char format) of each run of equally formatted text."""
        out = []
        block = self.editor.document().findBlock(start)
        while block.isValid() and block.position() <= end:
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    s = max(frag.position(), start)
                    e = min(frag.position() + frag.length(), end)
                    if s < e:
                        out.append((s, e, frag.charFormat()))
                it += 1
            block = block.next()
        return out

    # ------------------------------------------------ marker and line sorting

    def marker_color(self) -> QColor:
        """The colour of Highlight: the last one picked in Format > Highlight
        Colour, yellow at first."""
        color = QColor(self.settings.value("format/marker_color", DEFAULT_MARKER, type=str))
        return color if color.isValid() else QColor(DEFAULT_MARKER)

    @staticmethod
    def _ink_for(background: QColor) -> QColor:
        """Text colour that stays readable on a highlight, whatever the theme."""
        light = 0.299 * background.red() + 0.587 * background.green() + 0.114 * background.blue()
        return QColor("#000000") if light >= 140 else QColor("#ffffff")

    @staticmethod
    def _swatch(color: QColor) -> QIcon:
        pm = QPixmap(14, 14)
        pm.fill(color)
        return QIcon(pm)

    def _selection_has_highlight(self) -> bool:
        cursor = self.editor.textCursor()
        if not (self.editor.rich and cursor.hasSelection()):
            return False
        return any(fmt.background().style() != Qt.NoBrush and not fmt.isImageFormat()
                   for _s, _e, fmt in self._fragments(cursor.selectionStart(), cursor.selectionEnd()))

    def highlight_selection(self) -> bool:
        """Mark the selected text in the highlight colour, with text that
        stays readable on it."""
        if not self.editor.textCursor().hasSelection():
            if self.editor.isEnabled():
                self.statusBar().showMessage(tr("Select the text to highlight first."), 4000)
            return False
        if not self._rich_ready():
            return False
        color = self.marker_color()
        fmt = QTextCharFormat()
        fmt.setBackground(color)
        fmt.setForeground(self._ink_for(color))
        self.editor.textCursor().mergeCharFormat(fmt)
        self.editor.setFocus()
        return True

    def remove_highlight(self) -> bool:
        """Take the highlight off the selected text (and the text colour that
        Highlight put with it); other formatting stays."""
        cursor = self.editor.textCursor()
        if not (self.editor.isEnabled() and self._writable() and self.editor.rich and cursor.hasSelection()):
            return False
        edit = QTextCursor(self.editor.document())
        edit.beginEditBlock()
        changed = False
        for s, e, fmt in self._fragments(cursor.selectionStart(), cursor.selectionEnd()):
            if fmt.isImageFormat() or fmt.background().style() == Qt.NoBrush:
                continue
            new = QTextCharFormat(fmt)
            if (fmt.foreground().style() != Qt.NoBrush
                    and fmt.foreground().color() == self._ink_for(fmt.background().color())):
                new.clearForeground()
            new.clearBackground()
            edit.setPosition(s)
            edit.setPosition(e, QTextCursor.KeepAnchor)
            edit.setCharFormat(new)
            changed = True
        edit.endEditBlock()
        return changed

    def _selected_blocks(self, quiet: bool = False) -> list:
        """The lines (text blocks) the selection touches, when it spans two
        or more. A selection that ends at the very start of a line leaves
        that line out."""
        cursor = self.editor.textCursor()
        if not cursor.hasSelection():
            if not quiet:
                self.statusBar().showMessage(tr("Select the lines to sort first."), 4000)
            return []
        doc = self.editor.document()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        first, last = doc.findBlock(start), doc.findBlock(end)
        if last.blockNumber() > first.blockNumber() and last.position() == end:
            last = last.previous()
        if last.blockNumber() <= first.blockNumber():
            if not quiet:
                self.statusBar().showMessage(tr("Select two or more lines to sort."), 4000)
            return []
        blocks, block = [], first
        while block.isValid() and block.blockNumber() <= last.blockNumber():
            blocks.append(block)
            block = block.next()
        return blocks

    def sort_lines(self, descending: bool = False) -> bool:
        """Sort the selected lines A–Z (or Z–A). Each line keeps its
        formatting; one Ctrl+Z undoes it."""
        if not self.editor.isEnabled() or not self._writable():
            return False
        blocks = self._selected_blocks()
        if not blocks:
            return False
        lines = [b.text() for b in blocks]
        order = textfmt.sorted_line_order(lines, descending)
        if order == list(range(len(blocks))):
            self.statusBar().showMessage(tr("The lines are already in order."), 3000)
            return False
        # Each line as runs of equally formatted text (pictures included), with
        # its paragraph format; the paragraph format also says which list it is in.
        items = []
        for b in blocks:
            runs, it = [], b.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    runs.append((frag.text(), frag.charFormat()))
                it += 1
            items.append((runs, b.blockFormat(), b.charFormat()))
        doc = self.editor.document()
        start = blocks[0].position()
        edit = QTextCursor(doc)
        edit.beginEditBlock()
        edit.setPosition(start)
        edit.setPosition(blocks[-1].position() + blocks[-1].length() - 1, QTextCursor.KeepAnchor)
        edit.removeSelectedText()
        for n, i in enumerate(order):
            runs, block_fmt, char_fmt = items[i]
            if n:
                edit.insertBlock(block_fmt, char_fmt)
            else:
                edit.setBlockFormat(block_fmt)
                edit.setBlockCharFormat(char_fmt)
            for text, fmt in runs:
                if fmt.isImageFormat():
                    for _ in text:
                        edit.insertImage(fmt.toImageFormat())
                else:
                    edit.insertText(text, fmt)
        edit.endEditBlock()
        end = edit.position()
        edit.setPosition(start)
        edit.setPosition(end, QTextCursor.KeepAnchor)
        self.editor.setTextCursor(edit)
        return True

    def paste_plain(self) -> None:
        """Paste the clipboard's text without its formatting."""
        if not self.editor.isEnabled() or not self._writable():
            return
        text = QApplication.clipboard().text()
        if text:
            self.editor.insert_plain(text)
            self.editor.setFocus()

    def set_paste_plain_others(self, on: bool) -> None:
        self.settings.setValue("options/paste_plain", on)
        self.editor.plain_from_others = on

    def clear_formatting(self) -> None:
        if not self.editor.isEnabled() or not self._writable() or not self.editor.rich:
            return
        cursor = self.editor.textCursor()
        if not cursor.hasSelection():
            self.statusBar().showMessage(tr("Select the text to clear first."), 4000)
            return
        edit = QTextCursor(self.editor.document())
        edit.beginEditBlock()
        for s, e, fmt in self._fragments(cursor.selectionStart(), cursor.selectionEnd()):
            if fmt.isImageFormat():
                continue
            edit.setPosition(s)
            edit.setPosition(e, QTextCursor.KeepAnchor)
            edit.setCharFormat(QTextCharFormat())
        edit.endEditBlock()

    def _confirm_make_plain(self, pictures: bool) -> bool:
        return popups.confirm(self, tr("Convert to plain text?"),
                              tr("All formatting and pictures will be removed from this note.") if pictures
                              else tr("All formatting will be removed from this note."),
                              ok=tr("Remove Formatting"), danger=True, default_ok=False)

    def make_plain(self, confirm: bool = True) -> bool:
        if not self.editor.rich or not self.editor.isEnabled() or not self._writable():
            return False
        text = self.editor.toPlainText()
        if confirm and not self._confirm_make_plain("￼" in text):
            return False
        self.editor.set_rich(False)
        self.editor.setPlainText(text.replace("￼", ""))
        self._editor_dirty = True
        self.setWindowModified(True)
        return True

    def _format_rich(self, func) -> Optional[bool]:
        """Format-menu clean-ups that keep the formatting of a formatted note.
        Returns None when ``func`` has to work on plain text instead."""
        cursor = self.editor.textCursor()
        if cursor.hasSelection():
            start, end = cursor.selectionStart(), cursor.selectionEnd()
        else:
            start, end = 0, self.editor.document().characterCount() - 1
        edit = QTextCursor(self.editor.document())
        changed = False
        if func in (textfmt.to_upper, textfmt.to_lower):
            edit.beginEditBlock()
            for s, e, fmt in reversed(self._fragments(start, end)):
                if fmt.isImageFormat():
                    continue
                edit.setPosition(s)
                edit.setPosition(e, QTextCursor.KeepAnchor)
                old = edit.selectedText()
                new = func(old)
                if new != old:
                    edit.insertText(new, fmt)
                    changed = True
            edit.endEditBlock()
            return changed
        if func is textfmt.remove_leading_spaces:
            doc = self.editor.document()
            blocks = []
            block = doc.findBlock(start)
            while block.isValid() and block.position() <= end:
                blocks.append(block)
                block = block.next()
            edit.beginEditBlock()
            for block in reversed(blocks):
                text = block.text()
                n = len(text) - len(text.lstrip(" \t"))
                if n:
                    edit.setPosition(block.position())
                    edit.setPosition(block.position() + search.to_qt(text, n), QTextCursor.KeepAnchor)
                    edit.removeSelectedText()
                    changed = True
            edit.endEditBlock()
            return changed
        return None

    # ===================================================== icons and colours

    def set_note_look(self, icon: Optional[str] = None, color: Optional[str] = None) -> bool:
        item = self.tree.currentItem()
        if item is None or not self._writable():
            return False
        with self.tree_change(tr("Change Icon") if icon is not None else tr("Change Colour")):
            item.set_look(icon, color)
        self.tree.viewport().update()
        return True

    def choose_note_color(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        color = self._pick_color(QColor(item.color or "#1f5fbf"), tr("Note Colour"))
        if color.isValid():
            self.set_note_look(color=color.name())

    def _sync_look_menu(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        act = self.act_icons.get(item.icon)
        if act is not None:
            act.setChecked(True)
        act = self.act_colors.get(item.color)
        if act is not None:
            act.setChecked(True)
        else:
            for a in self.act_colors.values():
                a.setChecked(False)
        for kind, a in self.act_icons.items():
            a.setIcon(treestyle.note_icon(kind, item.color))

    # ============================================================ password

    def _ask_new_password(self) -> Optional[str]:
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("Set Password"))
        first, second = QLineEdit(), QLineEdit()
        for box in (first, second):
            box.setEchoMode(QLineEdit.Password)
        note = QLabel(tr("The file will be encrypted and saved as a Twigpad notes file (.twig).\n"
                      "If you forget the password, the notes can't be recovered."))
        note.setWordWrap(True)
        error = QLabel()
        error.setStyleSheet("color: #c0392b")
        form = QFormLayout(dlg)
        form.addRow(note)
        form.addRow("&Password:", first)
        form.addRow("&Repeat:", second)
        form.addRow(error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        form.addRow(buttons)
        buttons.rejected.connect(dlg.reject)

        def check():
            if not first.text():
                error.setText(tr("Type a password."))
            elif first.text() != second.text():
                error.setText(tr("The two passwords are different."))
            else:
                dlg.accept()
        buttons.accepted.connect(check)
        return first.text() if dlg.exec_() == QDialog.Accepted else None

    def _drop_plain_backup(self) -> None:
        """Delete the .bak this session made of the file before it had a password."""
        if self.path and self._backed_up_path == self.path:
            try:
                with open(self.path + ".bak", "rb") as fh:
                    plain = not twig.is_encrypted(fh.read(len(twig.ENC_MAGIC)))
                if plain:
                    os.remove(self.path + ".bak")
            except OSError:
                pass
            self._backed_up_path = None

    def set_password(self, password: Optional[str] = None) -> bool:
        if not twig.encryption_available():
            popups.warning(self, tr("Password protection is not available"),
                           tr("It needs {package}. Install it, then restart {app}.").format(package=tr(twig.MISSING_CRYPTO), app=APP_NAME))
            return False
        if not self._writable():
            return False
        if password is None:
            password = self._ask_new_password()
            if password is None:
                return False
        self.crypto = twig.derive_key(password)
        self._drop_plain_backup()
        self.setWindowModified(True)
        self._update_crypto_label()
        self._update_node_actions()
        self.statusBar().showMessage(tr("Password set. The file is encrypted from the next save."), 8000)
        return True

    def remove_password(self) -> None:
        if self.crypto is None or not self._writable():
            return
        self.crypto = None
        self.setWindowModified(True)
        self._update_crypto_label()
        self._update_node_actions()
        self.statusBar().showMessage(tr("Password removed. The next save is not encrypted."), 8000)

    def _update_crypto_label(self) -> None:
        self.crypto_label.setVisible(self.crypto is not None)

    # ======================================================= article edits

    def _goto(self, where) -> None:
        self.editor.moveCursor(where)
        self.editor.setFocus()

    def copy_article(self) -> None:
        """Copy the selection, or the whole article when nothing is selected."""
        if self.editor.textCursor().hasSelection():
            self.editor.copy()
            return
        keep = self.editor.textCursor()
        self.editor.selectAll()
        self.editor.copy()
        self.editor.setTextCursor(keep)
        self.statusBar().showMessage(tr("Copied the whole article."), 3000)

    def cut_article(self) -> None:
        """Cut the selection, or the whole article when nothing is selected."""
        if not self.editor.isEnabled() or not self._writable():
            return
        if not self.editor.textCursor().hasSelection():
            self.editor.selectAll()
        self.editor.cut()

    def _confirm_clear_article(self) -> bool:
        return popups.confirm(self, tr("Delete the whole article?"),
                              tr("All the text of this note will be deleted. You can bring it back with Undo."),
                              ok=tr("Delete"), danger=True, kind=popups.WARNING, default_ok=False)

    def delete_article_text(self) -> None:
        if not self.editor.isEnabled() or not self._writable():
            return
        cursor = self.editor.textCursor()
        if cursor.hasSelection():
            cursor.removeSelectedText()
        elif self.editor.document().characterCount() > 1 and self._confirm_clear_article():
            cursor.select(QTextCursor.Document)
            cursor.removeSelectedText()

    def replace_article_from_file(self, path: Optional[str] = None) -> bool:
        """Replace the article's text with a text file (Ctrl+Z brings it back)."""
        if not self.editor.isEnabled() or not self._writable():
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, tr("Text File into Article"), self._last_dir(), text_filters())
            if not path:
                return False
        text = self._read_text(path)
        if text is None:
            return False
        cursor = self.editor.textCursor()
        cursor.select(QTextCursor.Document)
        cursor.insertText(text)
        self.editor.moveCursor(QTextCursor.Start)
        return True

    def show_context_menu(self, widget) -> None:
        """Shift+F10: the right-click menu of the tree or the article."""
        if widget is self.tree:
            item = self.tree.currentItem()
            rect = self.tree.visualItemRect(item) if item is not None else self.tree.viewport().rect()
            self._tree_menu(rect.center())
        else:
            self._editor_menu(self.editor.cursorRect().center())

    # ======================================================= options

    def set_tab_switch(self, on: bool) -> None:
        """Tab switches panes; Ctrl+Tab then types a tab character in the article."""
        self.settings.setValue("options/tab_switch", on)
        self.act_switch_pane.setShortcuts([QKeySequence("F6")] if on else
                                          [QKeySequence("F6"), QKeySequence("Ctrl+Tab")])

    def pane_colors(self) -> dict:
        return {k: self.settings.value(f"colors/{k}", "", type=str) for k in COLOR_KEYS}

    def apply_pane_colors(self) -> None:
        colors = self.pane_colors()
        for widget, bg, fg in ((self.tree, "tree_bg", "tree_fg"), (self.editor, "article_bg", "article_fg")):
            pal = QApplication.palette(widget)
            for role, key in ((pal.Base, bg), (pal.Text, fg)):
                if colors[key] and QColor(colors[key]).isValid():
                    pal.setColor(role, QColor(colors[key]))
            widget.setPalette(pal)
            # The app style sheet gives the viewport (the area behind the rows
            # or the text) a palette of its own, so the colours go there too.
            widget.viewport().setPalette(pal)
            widget.viewport().update()

    def set_pane_color(self, key: str, color: str) -> None:
        if color:
            self.settings.setValue(f"colors/{key}", color)
        else:
            self.settings.remove(f"colors/{key}")
        self.apply_pane_colors()

    def choose_pane_colors(self) -> None:
        from PyQt5.QtWidgets import QPushButton
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("Colours"))
        form = QFormLayout(dlg)
        labels = {"tree_bg": tr("Tree &background:"), "tree_fg": tr("Tree &text:"),
                  "article_bg": tr("&Article background:"), "article_fg": tr("Article te&xt:")}

        def button_for(key):
            btn = QPushButton()

            def refresh():
                value = self.pane_colors()[key]
                btn.setText(value or tr("Default"))
                pm = QPixmap(14, 14)
                pm.fill(QColor(value) if value else Qt.transparent)
                btn.setIcon(QIcon(pm))

            def pick():
                current = QColor(self.pane_colors()[key] or (
                    self.tree if key.startswith("tree") else self.editor).palette().color(
                    QPalette.Base if key.endswith("bg") else QPalette.Text))
                color = self._pick_color(current, labels[key].replace("&", "").rstrip(":"))
                if color.isValid():
                    self.set_pane_color(key, color.name())
                    refresh()
            btn.clicked.connect(pick)
            refresh()
            return btn, refresh

        refreshers = []
        for key in COLOR_KEYS:
            btn, refresh = button_for(key)
            refreshers.append(refresh)
            form.addRow(labels[key], btn)
        buttons = QDialogButtonBox(QDialogButtonBox.Close | QDialogButtonBox.RestoreDefaults)
        buttons.rejected.connect(dlg.reject)

        def reset():
            for key in COLOR_KEYS:
                self.set_pane_color(key, "")
            for r in refreshers:
                r()
        buttons.button(QDialogButtonBox.RestoreDefaults).clicked.connect(reset)
        form.addRow(buttons)
        dlg.exec_()

    def _using_portable(self) -> bool:
        ini = portable.portable_ini()
        return bool(ini) and os.path.abspath(self.settings.fileName()) == os.path.abspath(ini)

    def set_portable(self, on: bool) -> bool:
        """Move the settings between the home folder and a file next to the program."""
        target = os.path.join(portable.program_dir(), portable.INI_NAME)
        old = self.settings
        if on:
            try:
                open(target, "a").close()
            except OSError as exc:
                self.act_portable.blockSignals(True)
                self.act_portable.setChecked(False)
                self.act_portable.blockSignals(False)
                popups.error(self, tr("Can't keep settings next to the program"),
                             tr("The program's folder can't be written to."), details=str(exc))
                return False
            new = QSettings(target, QSettings.IniFormat)
        else:
            new = QSettings(APP_ID, APP_ID)
        self._save_settings()
        for key in old.allKeys():
            new.setValue(key, old.value(key))
        new.sync()
        self.settings = new
        if not on and os.path.exists(target):
            try:
                os.remove(target)
            except OSError:
                pass
        where = target if on else "your home folder"
        self.statusBar().showMessage(tr("Settings are now kept in {where}.").format(where=where), 8000)
        return True

    # ================================================================ links

    def link_at_cursor(self, cursor=None) -> Optional[str]:
        cursor = cursor or self.editor.textCursor()
        block = cursor.block().text()
        pos = search.from_qt(block, cursor.positionInBlock())
        selection = cursor.selectedText() if cursor.hasSelection() else ""
        return links.link_at(block, pos, selection)

    def follow_link(self, link: Optional[str] = None) -> bool:
        link = link or self.link_at_cursor()
        if not link:
            self.statusBar().showMessage(tr("There is no link at the cursor."), 4000)
            return False
        kind, target = links.classify(link)
        if kind == links.NODE:
            item = links.resolve_node(
                [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())],
                target, lambda it: it.text(0),
                lambda it: [it.child(i) for i in range(it.childCount())])
            if item is None:
                self.statusBar().showMessage(tr("No node found for [{link}].").format(link=link), 6000)
                return False
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)
            self.tree.setFocus()
            return True
        if kind == links.FILE:
            path = os.path.expanduser(target)
            if not os.path.isabs(path):
                # Relative links are relative to the folder of the open file.
                base = os.path.dirname(os.path.abspath(self.path)) if self.path else os.getcwd()
                path = os.path.join(base, path)
            if not os.path.exists(path):
                self.statusBar().showMessage(tr("File not found: {path}").format(path=path), 6000)
                return False
            return self._open_url(QUrl.fromLocalFile(path))
        return self._open_url(QUrl(target, QUrl.TolerantMode))

    def _open_url(self, url: QUrl) -> bool:
        """Hand a link to the desktop (browser, mail program, file manager)."""
        ok = QDesktopServices.openUrl(url)
        if not ok:
            self.statusBar().showMessage(tr("Could not open {url}").format(url=url.toString()), 6000)
        return ok

    def insert_file_link(self, folder: bool = False) -> None:
        if not self.editor.isEnabled() or not self._writable():
            return
        if folder:
            path = QFileDialog.getExistingDirectory(self, tr("Link to Folder"), self._last_dir())
        else:
            path, _ = QFileDialog.getOpenFileName(self, tr("Link to File"), self._last_dir())
        if path:
            self.editor.insertPlainText(f"[file://{path}]")
            self.editor.setFocus()

    def eventFilter(self, obj, event) -> bool:
        if (event.type() == QEvent.Wheel and event.modifiers() & Qt.ControlModifier
                and obj in (self.editor.viewport(), self.tree.viewport())):
            delta = event.angleDelta().y()
            if delta:
                self.zoom_text("tree" if obj is self.tree.viewport() else "editor", 1 if delta > 0 else -1)
            return True
        if event.type() == QEvent.KeyPress and obj in (self.editor, self.tree):
            key, mods = event.key(), event.modifiers()
            if key == Qt.Key_F10 and mods == Qt.ShiftModifier:
                self.show_context_menu(obj)
                return True
            if self.act_tab_switch.isChecked():
                if key == Qt.Key_Tab and mods == Qt.NoModifier:
                    self.switch_pane()
                    return True
                if key == Qt.Key_Tab and mods == Qt.ControlModifier and obj is self.editor:
                    if not self.read_only:
                        self.editor.insertPlainText("\t")
                    return True
        if (obj is self.editor.viewport() and event.type() == QEvent.MouseButtonRelease
                and event.button() == Qt.LeftButton and event.modifiers() & Qt.ControlModifier):
            link = self.link_at_cursor(self.editor.cursorForPosition(event.pos()))
            if link:
                self.follow_link(link)
                return True
        return super().eventFilter(obj, event)

    # ============================================================== editing

    def insert_datetime(self, which: str) -> None:
        if not self.editor.isEnabled() or not self._writable():
            return
        now = QDateTime.currentDateTime()
        loc = QLocale()
        date = loc.toString(now.date(), QLocale.ShortFormat)
        time = loc.toString(now.time(), QLocale.ShortFormat)
        text = {"date": date, "time": time}.get(which, f"{date} {time}")
        self.editor.insertPlainText(text)

    def set_classic_tree(self, on: bool) -> None:
        self.tree.set_classic(on)
        self.settings.setValue("tree/classic", on)

    def set_word_wrap(self, on: bool) -> None:
        self.editor.setLineWrapMode(QTextEdit.WidgetWidth if on else QTextEdit.NoWrap)

    def _update_tab_width(self) -> None:
        self.editor.setTabStopDistance(4 * self.editor.fontMetrics().horizontalAdvance(" "))

    def _base_font(self, which: str) -> QFont:
        """The font chosen in View > Fonts (or the default), before any zoom."""
        return fonts.saved_font(self.settings, which)

    def text_zoom(self, which: str) -> int:
        return self.settings.value(f"view/{which}_zoom", 0, type=int)

    def apply_text_sizes(self) -> None:
        fonts.apply_app_font(self.settings)
        for which, widget in (("editor", self.editor), ("tree", self.tree)):
            font = self._base_font(which)
            size = font.pointSizeF() if font.pointSizeF() > 0 else 10.0
            font.setPointSizeF(max(5.0, size + self.text_zoom(which)))
            widget.setFont(font)
        self._update_tab_width()
        self._update_tree_icon_px()

    def _update_tree_icon_px(self) -> None:
        """Tree icons grow and shrink with the tree text: the chosen icon size
        is for the default tree font size."""
        base = self.settings.value("view/tree_icon_size", 16, type=int)
        if base not in TREE_ICON_SIZES.values():
            base = 16
        default_pt = fonts.default_font("tree").pointSizeF()
        scale = self.tree.font().pointSizeF() / default_pt if default_pt > 0 else 1.0
        px = int(round(base * scale / 2.0)) * 2
        self.tree.set_icon_px(max(12, min(64, px)))

    def _zoom_target(self) -> str:
        return "tree" if self.tree.hasFocus() else "editor"

    def zoom_text(self, which: str, step: int) -> None:
        """Larger (+1), smaller (-1) or normal (0) text in the tree or the article."""
        zoom = 0 if step == 0 else min(ZOOM_RANGE[1], max(ZOOM_RANGE[0], self.text_zoom(which) + step))
        self.settings.setValue(f"view/{which}_zoom", zoom)
        self.apply_text_sizes()
        size = (self.tree if which == "tree" else self.editor).font().pointSizeF()
        text = tr("Tree text size: {size:g} pt") if which == "tree" else tr("Article text size: {size:g} pt")
        self.statusBar().showMessage(text.format(size=size), 2000)

    def set_tree_icon_size(self, px: int, remember: bool = True) -> None:
        if px not in self.act_tree_icon_sizes:
            px = 16
        self.act_tree_icon_sizes[px].setChecked(True)
        if remember or px != self.settings.value("view/tree_icon_size", 16, type=int):
            self.settings.setValue("view/tree_icon_size", px)
        self._update_tree_icon_px()

    def fonts_dialog(self, which: str = "editor") -> "fonts.FontsDialog":
        return fonts.FontsDialog(self, which)

    def choose_font(self, which: str) -> None:
        """The Fonts window: interface, tree and article fonts with a preview."""
        self.fonts_dialog(which).exec_()

    def reset_fonts(self) -> None:
        for which in fonts.PANES:
            self.settings.remove(f"fonts/{which}")
        for which in ("editor", "tree"):
            self.settings.remove(f"view/{which}_zoom")
        self.apply_text_sizes()

    # =============================================================== search

    def find_dialog(self) -> FindDialog:
        if self._find_dialog is None:
            self._find_dialog = FindDialog(self)
        return self._find_dialog

    def show_find(self, replace: bool = False, scope: Optional[int] = None) -> None:
        self.find_dialog().show_dialog(replace, scope)

    def tree_search_dialog(self) -> TreeSearchDialog:
        if self._tree_search is None:
            self._tree_search = TreeSearchDialog(self)
        return self._tree_search

    def search_tree(self) -> None:
        """The Tree Search window: every node whose title or article matches."""
        self.tree_search_dialog().show_dialog()

    def find_here(self) -> None:
        """Ctrl+F in the article searches this article; in the tree, the whole tree."""
        from .finddialog import SCOPE_NODE
        if self.editor.hasFocus():
            self.show_find(False, SCOPE_NODE)
        else:
            self.search_tree()

    def find_again(self, backward: bool = False) -> None:
        dlg = self.find_dialog()
        if not dlg.find_edit.text():
            self.show_find(False)
        else:
            dlg.find(backward)
            if dlg.status.text():
                self.statusBar().showMessage(dlg.status.text(), 5000)

    # =============================================================== files

    def _update_title(self) -> None:
        if self.path:
            name = os.path.basename(self.path)
        else:
            name = self.source_name or tr("Untitled")
        self.setWindowTitle(tr("{name}[*] - {APP_NAME}").format(name=name, APP_NAME=APP_NAME))

    def _set_document(self, doc: Document) -> None:
        self._editing_item = None
        self.editor.images.clear()
        self.editor.images.update(doc.images)
        self.editor.document().clear()   # forget cached pictures of the previous file
        self.crypto = doc.crypto
        self._plain_ok_path = None
        self._update_crypto_label()
        self._loading = True
        try:
            self.tree.load_document(doc)
        finally:
            self._loading = False
        self.tree_history.clear()
        self._update_undo_actions()
        self._reset_tabs()
        self._show_item(self.tree.currentItem())
        self.info_timer.start()
        self._backed_up_path = None
        self._copy_dirty = False      # a freshly opened file needs no backup copy yet
        if self._find_dialog is not None:
            self._find_dialog.last_match = None
        if self._tree_search is not None:
            self._tree_search.clear()
        self.tree.setFocus()

    def maybe_save(self) -> bool:
        """Ask about unsaved changes. Returns False if the user cancelled."""
        self._commit_editor()
        if not self.isWindowModified():
            return True
        name = os.path.basename(self.path) if self.path else (self.source_name or tr("Untitled"))
        answer = popups.show(
            self, popups.WARNING, tr("Save changes to \"{name}\"?").format(name=name),
            tr("If you don't save, your changes will be lost."),
            (("discard", tr("Don't Save"), popups.NORMAL), ("cancel", tr("Cancel"), popups.CANCEL),
             ("save", tr("Save"), popups.PRIMARY)), "save")
        if answer == "save":
            return self.save()
        return answer == "discard"

    def new_file(self, confirm: bool = True) -> None:
        if confirm and not self.maybe_save():
            return
        doc = Document()
        doc.root.add_child(Node(NEW_FILE_TITLE))
        self._set_document(doc)
        self.path = None
        self.source_name = ""
        self.encoding = "cp1252"
        self.set_read_only(False)
        self._watch(None)
        self.setWindowModified(False)
        self._update_title()

    def _last_dir(self) -> str:
        return self.settings.value("files/last_dir", os.path.expanduser("~"), type=str)

    def open_file(self, path: Optional[str] = None) -> bool:
        if not self.maybe_save():
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, tr("Open"), self._last_dir(), file_filters())
            if not path:
                return False
        return self.load_path(path)

    def _read_tree_file(self, path: str) -> Optional[Document]:
        name = os.path.basename(path)
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            if not twig.looks_like_twig(data):
                doc = hjt.load_bytes(data, path)
            else:
                password, retry = None, False
                while True:
                    try:
                        doc = twig.load_bytes(data, password)
                        break
                    except (twig.PasswordRequired, twig.WrongPassword) as exc:
                        retry = isinstance(exc, twig.WrongPassword)
                        password = self._ask_password(name, retry)
                        if password is None:
                            return None
            doc.path = path
            return doc
        except (OSError, hjt.HjtFormatError, twig.TwigFormatError, zipfile.BadZipFile) as exc:
            popups.error(self, tr("Could not open \"{name}\"").format(name=name),
                         tr("The file could not be read. It may be damaged, or not a notes file."),
                         details=str(exc))
            return None

    def _ask_password(self, name: str, retry: bool) -> Optional[str]:
        """Ask for the password of a protected file (None = cancelled)."""
        if retry:
            return popups.get_text(self, tr("Wrong password"), tr("Try the password for \"{name}\" again.").format(name=name),
                                   password=True, ok=tr("Unlock"), kind=popups.ERROR)
        return popups.get_text(self, tr("This file is password protected"),
                               tr("Enter the password for \"{name}\".").format(name=name), password=True, ok=tr("Unlock"),
                               placeholder=tr("Password"))

    def _show_repairs(self, doc: Document) -> None:
        if not doc.warnings:
            return
        popups.warning(self, tr("Some parts of the file needed repair"),
                       tr("The file was opened. Check the details, then save to keep the repaired copy."),
                       details="\n".join(doc.warnings))

    def load_path(self, path: str) -> bool:
        """Load without asking about unsaved changes (callers do that)."""
        doc = self._read_tree_file(path)
        if doc is None:
            return False
        if not doc.top_nodes:
            doc.root.add_child(Node(NEW_FILE_TITLE))
        wrapped = doc.ensure_single_root(
            os.path.splitext(os.path.basename(path))[0].split(".")[0] or NEW_FILE_TITLE)
        self._set_document(doc)
        # .twig files are UTF-8; a later Save As .hjt picks the Windows encoding again.
        self.encoding = "cp1252" if path.lower().endswith(".twig") else doc.encoding
        self.settings.setValue("files/last_dir", os.path.dirname(os.path.abspath(path)))
        self._add_recent(path)

        # Backups and archives are imported: Save asks for a new .hjt name
        # instead of overwriting the backup.
        imported = not path.lower().endswith(OWN_EXTS)
        locked = False
        if imported:
            self._watch(None)
            self.path = None
            base = os.path.basename(path)
            for suffix in (".bak", ".BAK", "~", ".zip", ".ZIP"):
                if base.endswith(suffix):
                    base = base[: -len(suffix)]
            if not base.lower().endswith(".hjt"):
                base += ".hjt"
            self.source_name = base
            self.setWindowModified(True)
            self.statusBar().showMessage(
                tr("Imported {name}. Use Save to keep it as a new file.").format(name=os.path.basename(path)), 10000)
        else:
            self.path = path
            self.source_name = ""
            self.setWindowModified(wrapped)
            self._watch(path)
            locked = not os.access(path, os.W_OK)
            self.statusBar().showMessage(
                tr("Opened {path}").format(path=path)
                + ((" " + tr("(read only: the file can't be changed)")) if locked else ""), 5000)
        self.set_read_only(locked)
        self._update_title()
        self._show_repairs(doc)
        return True

    def import_tree_file(self, path: Optional[str] = None) -> bool:
        if not self._writable():
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, tr("Import Tree File or Backup"),
                                                  self._last_dir(), file_filters())
            if not path:
                return False
        doc = self._read_tree_file(path)
        if doc is None:
            return False
        if not doc.top_nodes:
            self.statusBar().showMessage(tr("That file has no nodes."), 4000)
            return False
        self._commit_editor()
        for name, data in doc.images.items():
            self.editor.images.setdefault(name, data)
        with self.tree_change(tr("Import")):
            self._insert_under_current(doc.top_nodes)
        n = doc.node_count()
        self.statusBar().showMessage(ntr("Imported {n} node from {name}.", "Imported {n} nodes from {name}.", n).format(n=n, name=os.path.basename(path)), 6000)
        self._show_repairs(doc)
        return True

    def _read_text(self, path: str) -> Optional[str]:
        try:
            with open(path, "rb") as fh:
                text, _enc = hjt.decode_bytes(fh.read())
        except OSError as exc:
            popups.error(self, tr("Could not read the file"), path, details=str(exc))
            return None
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def import_text_file(self, path: Optional[str] = None) -> bool:
        return self.import_text_files([path] if path else None)

    def import_text_files(self, paths: Optional[List[str]] = None) -> bool:
        """Add each text file as a new node inside the selected node."""
        if not self._writable():
            return False
        if paths is None:
            paths, _ = QFileDialog.getOpenFileNames(self, tr("Import Text Files"), self._last_dir(), text_filters())
            if not paths:
                return False
        nodes = []
        for path in paths:
            text = self._read_text(path)
            if text is not None:
                nodes.append(Node(os.path.splitext(os.path.basename(path))[0], text))
        if not nodes:
            return False
        self._commit_editor()
        with self.tree_change(tr("Import")):
            self._insert_under_current(nodes)
        n = len(nodes)
        self.statusBar().showMessage(ntr("Imported {n} text file.", "Imported {n} text files.", n).format(n=n), 5000)
        return True

    def import_csv_file(self, path: Optional[str] = None) -> bool:
        """Add a node for every row of a CSV file inside the selected node."""
        if not self._writable():
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, tr("Import CSV File"), self._last_dir(),
                                                  _filters((N_("CSV files"), "*.csv *.CSV *.tsv *.txt"), ALL_FILES))
            if not path:
                return False
        text = self._read_text(path)
        if text is None:
            return False
        nodes = importers.csv_to_nodes(text)
        if not nodes:
            self.statusBar().showMessage(tr("That file has no rows."), 4000)
            return False
        self._commit_editor()
        with self.tree_change(tr("Import")):
            self._insert_under_current(nodes)
        n = len(nodes)
        self.statusBar().showMessage(ntr("Imported {n} row from {name}.", "Imported {n} rows from {name}.", n).format(n=n, name=os.path.basename(path)), 5000)
        return True

    def insert_text_file(self, path: Optional[str] = None) -> bool:
        """Insert the contents of a text file at the cursor."""
        if not self.editor.isEnabled() or not self._writable():
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, tr("Insert Text from File"), self._last_dir(), text_filters())
            if not path:
                return False
        text = self._read_text(path)
        if text is None:
            return False
        self.editor.insertPlainText(text)
        self.editor.setFocus()
        return True

    def format_text(self, func) -> bool:
        """Apply a Format-menu change to the selection, or to the whole article
        when nothing is selected. One Ctrl+Z undoes it."""
        if not self.editor.isEnabled() or not self._writable():
            return False
        if self.editor.rich:
            done = self._format_rich(func)
            if done is not None:
                return done
        cursor = self.editor.textCursor()
        whole = not cursor.hasSelection()
        if whole:
            old = self.editor.toPlainText()
            pos = cursor.position()
            cursor.select(QTextCursor.Document)
        else:
            old = cursor.selectedText().replace(" ", "\n")
            start = cursor.selectionStart()
        new = func(old)
        if new == old:
            return False
        cursor.beginEditBlock()
        cursor.insertText(new)
        cursor.endEditBlock()
        if whole:
            cursor.setPosition(min(pos, self.editor.document().characterCount() - 1))
        else:
            cursor.setPosition(start)
            cursor.setPosition(start + search.to_qt(new, len(new)), QTextCursor.KeepAnchor)
        self.editor.setTextCursor(cursor)
        return True

    def _nodes_for(self, scope: str) -> List[Node]:
        self._commit_editor()
        cur = self.tree.currentItem()
        if scope == "all" or cur is None:
            return self.tree.to_document().top_nodes
        node = NoteTree.item_to_node(cur)
        if scope == "node":
            node.children = []
        return [node]

    _EXPORT_KINDS = {
        "text": (N_("Export as Text"), ".txt", ((N_("Text files"), "*.txt"), ALL_FILES)),
        "html": (N_("Export as HTML"), ".html", ((N_("Web pages"), "*.html *.htm"), ALL_FILES)),
        "hjt": (N_("Export as Tree File"), ".hjt", ((N_("Tree notes"), "*.hjt"),)),
        "twig": (N_("Export as Twigpad File"), ".twig", ((N_("Twigpad notes"), "*.twig"),)),
    }

    def export_text(self, scope: str, path: Optional[str] = None) -> bool:
        return self.export_file("text", scope, path)

    def export_file(self, kind: str, scope: str, path: Optional[str] = None) -> bool:
        """Export the selected node ('node'), its branch ('branch') or the whole
        file ('all') as plain text, an HTML page or a separate .hjt file."""
        nodes = self._nodes_for(scope)
        caption, ext, filters = self._EXPORT_KINDS[kind]
        if path is None:
            if scope == "all":
                base = os.path.splitext(os.path.basename(self.path or self.source_name or tr("Untitled")))[0]
            else:
                base = nodes[0].title
            safe = "".join(c if c not in '/\\:*?"<>|' else "_" for c in base).strip() or "export"
            path, _ = QFileDialog.getSaveFileName(self, tr(caption), os.path.join(self._last_dir(), safe + ext),
                                                  _filters(*filters))
            if not path:
                return False
            if not os.path.splitext(path)[1]:
                path += ext
        if kind in ("hjt", "twig") and self.path and os.path.abspath(path) == os.path.abspath(self.path):
            popups.warning(self, tr("Choose a different name"), tr("That is the file you have open."))
            return False
        try:
            if kind in ("hjt", "twig"):
                doc = Document()
                if len(nodes) == 1:
                    doc.root.add_child(nodes[0])
                else:
                    wrapper = doc.root.add_child(Node(NEW_FILE_TITLE))
                    for n in nodes:
                        wrapper.add_child(n)
                if kind == "twig":
                    doc.images = dict(self.editor.images)
                    doc.crypto = self.crypto     # a protected file's branch stays protected
                    twig.save(doc, path)
                else:
                    for node, _level in doc.walk():
                        node.text = node.text.replace("\ufffc", "")
                    hjt.save(doc, path, self.encoding)
            else:
                if kind == "html":
                    title = os.path.splitext(os.path.basename(self.path or self.source_name or ""))[0]
                    content = export.html_page(nodes, title if scope == "all" else "", self.editor.images)
                else:
                    content = export.outline_text(nodes)
                with open(path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(content)
        except OSError as exc:
            popups.error(self, tr("Could not export"), tr("\"{path}\" could not be written.").format(path=path), details=str(exc))
            return False
        self.statusBar().showMessage(tr("Exported to {path}").format(path=path), 5000)
        return True

    def print_font(self) -> QFont:
        """The font for printing: the editor's font at the print size
        (Print Preview > Font size), which is kept apart from the editor's."""
        font = QFont(self._base_font("editor"))
        base = font.pointSizeF() if font.pointSizeF() > 0 else 10.0
        size = self.settings.value("print/font_size", base, type=float)
        font.setPointSizeF(min(printing.MAX_PT, max(printing.MIN_PT, size)))
        return font

    def print_columns(self) -> int:
        n = self.settings.value("print/columns", 1, type=int)
        return n if n in printing.COLUMN_CHOICES else 1

    def print_to(self, printer, scope: str = "branch") -> int:
        """Paint the nodes on ``printer`` with the print font and columns."""
        document = printing.make_document(export.outline_html(self._nodes_for(scope)), self.print_font(),
                                          self.editor.images, twig.IMAGE_SCHEME)
        return printing.render(printer, document, self.print_columns())

    def _remember_print_options(self, size: float, columns: int) -> None:
        self.settings.setValue("print/font_size", size)
        self.settings.setValue("print/columns", columns)

    def print_nodes(self, scope: str = "branch") -> None:
        """Print preview of the selected node ('node'), its branch ('branch')
        or the whole file ('all'). The preview's toolbar sets the font size
        and the number of columns for printing."""
        from PyQt5.QtPrintSupport import QPrinter, QPrintPreviewDialog

        printer = QPrinter(QPrinter.HighResolution)
        preview = QPrintPreviewDialog(printer, self)
        preview.setWindowTitle(tr("Print Preview"))
        preview.paintRequested.connect(lambda p: self.print_to(p, scope))
        options = printing.add_options(preview, self.print_font().pointSizeF(), self.print_columns())
        if options is not None:
            options.changed.connect(self._remember_print_options)
        preview.resize(1000, 720)
        preview.exec_()

    def save(self) -> bool:
        if self.read_only:
            return self.save_as()
        if not self.path:
            return self.save_as()
        return self._write(self.path)

    def _current_document(self) -> Document:
        """The open file as a Document, with images and password settings."""
        self._commit_editor()
        doc = self.tree.to_document()
        doc.images = dict(self.editor.images)
        doc.crypto = self.crypto
        return doc

    def save_as(self, twig_format: Optional[bool] = None) -> bool:
        """Ask for a name and save. A file that uses formatting, pictures,
        icons, colours or a password is offered as .twig first."""
        if twig_format is None:
            twig_format = self._current_document().needs_twig()
        ext = ".twig" if twig_format else ".hjt"
        start = self.path or os.path.join(self._last_dir(), self.source_name or "Untitled.hjt")
        start = os.path.splitext(start)[0] + ext
        filters = f"{twig_filter()};;{hjt_filter()}" if twig_format else f"{hjt_filter()};;{twig_filter()}"
        path, chosen = QFileDialog.getSaveFileName(self, tr("Save As"), start, filters)
        if not path:
            return False
        if not os.path.splitext(path)[1]:
            path += ".twig" if chosen == twig_filter() else ".hjt"
        return self._write(path)

    def _ask_save_format(self, name: str, reasons: List[str]) -> Optional[str]:
        """'twig', 'hjt' (drop what .hjt can't hold) or None (cancel)."""
        answer = popups.show(
            self, popups.QUESTION, tr("Keep the formatting?"),
            tr("“{name}” uses {features}, which a .hjt file can't store. Save it as a {app} notes file (.twig) to keep everything, or as .hjt with plain text only.").format(name=name, features=_and_list(reasons), app=APP_NAME),
            (("hjt", tr("Save as Plain .hjt"), popups.NORMAL), ("cancel", tr("Cancel"), popups.CANCEL),
             ("twig", tr("Save as .twig..."), popups.PRIMARY)), "twig")
        return answer if answer in ("twig", "hjt") else None

    @staticmethod
    def _twig_reasons(doc: Document) -> List[str]:
        nodes = [n for n, _ in doc.walk()]
        reasons = []
        if any(n.html for n in nodes):
            reasons.append(tr("formatted text"))
        if any(n.icon or n.color for n in nodes):
            reasons.append(tr("note icons or colours"))
        if doc.crypto is not None:
            reasons.append(tr("a password"))
        return reasons

    def _make_backup(self, path: str) -> None:
        """Once per opened file, copy the version on disk to ``<file>.bak``."""
        if not self.act_backup.isChecked() or self._backed_up_path == path or not os.path.exists(path):
            return
        if self.crypto is not None:
            try:
                with open(path, "rb") as fh:
                    protected = twig.is_encrypted(fh.read(len(twig.ENC_MAGIC)))
            except OSError:
                protected = False
            if not protected:
                # Never keep an unencrypted copy of a file that now has a password.
                self._backed_up_path = path
                bak = path + ".bak"
                if os.path.exists(bak):
                    self.statusBar().showMessage(
                        tr("Note: the older backup copy {name} is not password protected. Delete it if it should stay private.").format(name=os.path.basename(bak)), 20000)
                return
        try:
            shutil.copy2(path, path + ".bak")
            self._backed_up_path = path
        except OSError as exc:
            self.statusBar().showMessage(tr("Could not write backup copy: {exc}").format(exc=exc), 8000)

    def _write(self, path: str, quiet: bool = False) -> bool:
        self._commit_editor()
        if (self.path and path == self.path and self._disk_stamp is not None
                and self._stamp(path) not in (None, self._disk_stamp)):
            if quiet or not self._confirm_overwrite(os.path.basename(path)):
                if quiet:
                    self.statusBar().showMessage(
                        tr("Auto-save skipped: the file was changed by another program."), 10000)
                return False
        doc = self._current_document()
        as_twig = path.lower().endswith(".twig")
        if not as_twig and doc.needs_twig() and self._plain_ok_path != path:
            if quiet:
                self.statusBar().showMessage(
                    tr("Auto-save skipped: choose how to save the formatting first (File > Save)."), 10000)
                return False
            choice = self._ask_save_format(os.path.basename(path), self._twig_reasons(doc))
            if choice is None:
                return False
            if choice == "twig":
                return self.save_as(twig_format=True)
            self._plain_ok_path = path
        if not as_twig:
            for node, _level in doc.walk():
                node.text = node.text.replace("\ufffc", "")   # picture placeholders
        self._make_backup(path)
        try:
            if as_twig:
                twig.save(doc, path)
            else:
                hjt.save(doc, path, self.encoding)
        except (OSError, ValueError) as exc:
            if quiet:
                self.statusBar().showMessage(tr("Auto-save failed: {exc}").format(exc=exc), 10000)
            else:
                popups.error(self, tr("Could not save \"{name}\"").format(name=os.path.basename(path)),
                             tr("Your changes are still open here. Try saving somewhere else with Save As."),
                             details=f"{path}\n\n{exc}")
            return False
        self.path = path
        self.source_name = ""
        if not as_twig:
            self.encoding = doc.encoding
        self._watch(path)
        self.settings.setValue("files/last_dir", os.path.dirname(os.path.abspath(path)))
        self._add_recent(path)
        self.setWindowModified(False)
        self._update_title()
        when = QLocale().toString(QDateTime.currentDateTime().time(), QLocale.ShortFormat)
        self.statusBar().showMessage((tr("Auto-saved {path} at {when}") if quiet else tr("Saved {path} at {when}")).format(path=path, when=when), 5000)
        return True

    def set_autosave(self, on: bool) -> None:
        self.settings.setValue("options/autosave", on)
        self._update_autosave_timer()

    def set_autosave_copy(self, on: bool) -> None:
        self.settings.setValue("options/autosave_copy", on)
        self._update_autosave_timer()

    def _update_autosave_timer(self) -> None:
        if self.act_autosave.isChecked() or self.act_autosave_copy.isChecked():
            if not self.autosave_timer.isActive():
                self.autosave_timer.start()
        else:
            self.autosave_timer.stop()

    def autosave(self) -> None:
        self._commit_editor()
        if self.act_autosave_copy.isChecked():
            self.write_copy()
        if self.act_autosave.isChecked() and self.path and self.isWindowModified() and not self.read_only:
            self._write(self.path, quiet=True)

    def copy_path(self, doc: Optional[Document] = None) -> str:
        """Where the backup copy goes: ``notes.hjt`` -> ``notes-copy.hjt``.
        A .hjt file with formatting that .hjt can't hold gets a .twig copy,
        so the copy loses nothing."""
        root, ext = os.path.splitext(self.path)
        if (doc is not None and ext.lower() != ".twig" and doc.needs_twig()
                and self._plain_ok_path != self.path):
            ext = ".twig"
        return f"{root}-copy{ext or '.hjt'}"

    def write_copy(self) -> bool:
        """Write the open file as it is now to its backup copy, if it changed
        since the last copy. The file itself is not touched. Password-protected
        files stay encrypted in the copy."""
        if not (self.path and self._copy_dirty):
            return False
        doc = self._current_document()
        path = self.copy_path(doc)
        try:
            if path.lower().endswith(".twig"):
                twig.save(doc, path)
            else:
                for node, _level in doc.walk():
                    node.text = node.text.replace("\ufffc", "")   # picture placeholders
                hjt.save(doc, path, self.encoding)
        except (OSError, ValueError) as exc:
            self.statusBar().showMessage(tr("Could not write the backup copy: {exc}").format(exc=exc), 10000)
            return False
        self._copy_dirty = False
        when = QLocale().toString(QDateTime.currentDateTime().time(), QLocale.ShortFormat)
        self.statusBar().showMessage(tr("Backup copy saved to {path} at {when}").format(path=path, when=when), 5000)
        return True

    # ================================================================ misc

    # ======================================================= theme

    def set_language(self, choice: str, ask: bool = True) -> Optional[str]:
        """Use another language for menus and windows. It takes effect when
        Twigpad starts again, so this offers to restart now. Returns the
        answer ("restart" or "later"), or None when nothing changes."""
        if choice != i18n.AUTO and choice not in i18n.LANGUAGES:
            return None
        self.settings.setValue("view/language", choice)
        self.settings.sync()
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, MainWindow):
                widget.act_languages[choice].setChecked(True)
        code = i18n.resolve(choice)
        if code == i18n.current or not ask:
            return None
        # Asked in the new language: whoever chose it can read that one.
        t = lambda text: i18n.tr_in(code, text)   # noqa: E731
        answer = popups.show(
            self, popups.INFO, t(N_("Restart Twigpad to change the language?")),
            t(N_("Menus and windows will be in {language} after Twigpad restarts. "
                 "You will be asked about unsaved changes first.")).format(language=i18n.LANGUAGES[code]),
            (("later", t(N_("Later")), popups.CANCEL), ("restart", t(N_("Restart Now")), popups.PRIMARY)), "restart")
        if answer == "restart":
            self.restart()
        return answer

    def restart(self) -> bool:
        """Close every window (asking about unsaved changes) and start again,
        reopening the file that was open here."""
        reopen = self.path if self.path and os.path.exists(self.path) else None
        for widget in list(QApplication.topLevelWidgets()):
            if isinstance(widget, MainWindow) and widget.isVisible() and not widget.close():
                return False
        program, args, env = desktop.restart_command()
        proc = QProcess()
        proc.setProgram(program)
        proc.setArguments(args + ([reopen] if reopen else []))
        if env:
            penv = QProcessEnvironment.systemEnvironment()
            for key, value in env.items():
                penv.insert(key, value)
            proc.setProcessEnvironment(penv)
        proc.startDetached()
        QApplication.quit()
        return True

    def set_theme(self, name: str) -> None:
        """Light, dark, automatic (follows the desktop) or the desktop's own style."""
        self.act_themes[name].setChecked(True)
        self.settings.setValue("view/theme", name)
        theme.apply(name)
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, MainWindow):
                widget.act_themes[name].setChecked(True)
                widget._theme_changed()

    def _theme_changed(self) -> None:
        self.apply_pane_colors()
        self._set_drawn_icons()
        self.link_highlighter.refresh_colors()
        self.tree.viewport().update()

    def _toolbar_icon_names(self) -> dict:
        return {
            self.act_new: "new", self.act_open: "open", self.act_save: "save", self.act_print: "print",
            self.act_options: "options",
            self.act_cut: "cut", self.act_copy: "copy", self.act_paste: "paste",
            self.act_delete_text: "delete-text",
            self.act_add_child: "node-child", self.act_add_before: "node-before",
            self.act_add_after: "node-after", self.act_delete: "node-delete", self.act_rename: "rename",
            self.act_find: "find", self.act_search_tree: "search-tree",
            self.act_view_modes["both"]: "view-both", self.act_view_modes["tree"]: "view-tree",
            self.act_view_modes["article"]: "view-article", self.act_word_wrap: "word-wrap",
            self.act_follow_link: "link", self.act_move_up: "move-up", self.act_move_down: "move-down",
            self.act_move_left: "move-left", self.act_move_right: "move-right",
            self.act_expand_branch: "expand", self.act_collapse_branch: "collapse",
            self.act_undo: "undo", self.act_redo: "redo", self.act_bold: "bold", self.act_italic: "italic",
            self.act_focus: "focus", self.act_unfocus: "unfocus",
            self.act_report_bug: "bug", self.act_request_feature: "idea", self.act_shortcuts: "keyboard",
        }

    def _set_drawn_icons(self) -> None:
        """Toolbar icons are drawn in the theme's colours, so redraw them after
        a theme change."""
        if iconset.available():
            for act, name in self._toolbar_icon_names().items():
                act.setIcon(iconset.icon(name))
            return
        # Without Qt's SVG module: the simpler drawn icons and desktop icons.
        self.act_add_child.setIcon(icons.node_child())
        self.act_add_before.setIcon(icons.node_before())
        self.act_add_after.setIcon(icons.node_after())
        self.act_delete.setIcon(icons.node_delete())
        self.act_rename.setIcon(icons.node_rename())
        self.act_delete_text.setIcon(icons.cross())
        for mode, make in (("both", icons.view_both), ("tree", icons.view_tree), ("article", icons.view_article)):
            self.act_view_modes[mode].setIcon(make())
        for act, make in ((self.act_move_up, icons.move_up), (self.act_move_down, icons.move_down),
                          (self.act_move_left, icons.move_left), (self.act_move_right, icons.move_right)):
            act.setIcon(make())
        self.act_expand_branch.setIcon(icons.expand_branch())
        self.act_collapse_branch.setIcon(icons.collapse_branch())
        self.act_cut.setIcon(icons.themed_drawn("edit-cut", icons.cut))
        self.act_copy.setIcon(icons.themed_drawn("edit-copy", icons.copy))
        self.act_paste.setIcon(icons.themed_drawn("edit-paste", icons.paste))
        self.act_bold.setIcon(icons.themed_drawn("format-text-bold", icons.bold))
        self.act_italic.setIcon(icons.themed_drawn("format-text-italic", icons.italic))

    # ======================================================= about

    def open_web(self, url: str) -> bool:
        ok = QDesktopServices.openUrl(QUrl(url))
        if not ok:
            self.statusBar().showMessage(tr("Couldn't open {url}").format(url=url), 8000)
        return ok

    def _link_label(self, html: str, wrap: bool = True) -> QLabel:
        label = QLabel(html)
        label.setWordWrap(wrap)
        label.setTextFormat(Qt.RichText)
        label.setTextInteractionFlags(Qt.TextBrowserInteraction)
        label.setOpenExternalLinks(False)
        label.linkActivated.connect(self.open_web)
        return label

    def _about_dialog(self) -> QDialog:
        import html
        import platform
        from PyQt5.QtCore import QT_VERSION_STR
        from PyQt5.QtWidgets import QHBoxLayout, QPushButton
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("About {APP_NAME}").format(APP_NAME=APP_NAME))
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 22, 24, 16)
        lay.setSpacing(12)
        head = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(icons.app_icon().pixmap(72, 72))
        head.addWidget(logo, 0, Qt.AlignTop)
        sub = theme.mix(self.palette().color(QPalette.Window), self.palette().color(QPalette.WindowText), 0.65)
        title = QLabel("<div style='font-size:20pt; font-weight:600'>{}</div><div style='color:{}'>{}</div><div style='margin-top:6px'>{}</div>".format(
            APP_NAME, sub.name(), tr("Version {version}").format(version=__version__),
            tr("Organize notes, ideas and knowledge in a tree.")))
        title.setWordWrap(False)
        head.addWidget(title, 1)
        lay.addLayout(head)
        lay.addWidget(self._link_label(
            tr("Made by {developer} at {company}.").format(
                developer=f"<a href='{developer.DEVELOPER_URL}'>{developer.DEVELOPER}</a>",
                company=f"<a href='{developer.WEBSITE}'>{developer.COMPANY}</a>")))
        lay.addWidget(self._link_label(
            tr("{app} is free software (GPL 3.0 or later). If it is useful to you, please consider supporting its development, and have a look at my other apps.").format(app=APP_NAME)))
        lay.addWidget(self._link_label(
            tr("Found a problem? {link}.").format(
                link=f"<a href='{html.escape(self.bug_report_url())}'>{tr('Report a bug on GitHub')}</a>")))
        small = QLabel(f"<span style='color:{sub.name()}'>Qt {QT_VERSION_STR} · Python {platform.python_version()}</span>")
        lay.addWidget(small)
        row = QHBoxLayout()
        donate = QPushButton(treestyle.note_icon("heart"), " " + tr("Support the Developer"))
        donate.setObjectName("accent")
        donate.clicked.connect(lambda: self.open_web(developer.DONATE_URL))
        more = QPushButton(tr("More Apps"))
        more.clicked.connect(self.show_more_apps)
        close = QPushButton(tr("Close"))
        close.setDefault(True)
        close.clicked.connect(dlg.accept)
        row.addWidget(donate)
        row.addWidget(more)
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)
        dlg.setMinimumWidth(520)
        return dlg

    def bug_report_url(self) -> str:
        return developer.bug_report_url(self._system_info())

    def report_bug(self) -> None:
        """Open a new GitHub issue with the versions filled in; the user writes the rest."""
        self.open_web(self.bug_report_url())
        self.statusBar().showMessage(tr("Opened a new bug report in your web browser"), 5000)

    def _system_info(self) -> dict:
        from PyQt5.QtCore import PYQT_VERSION_STR, qVersion
        return developer.system_info(__version__, qVersion(), PYQT_VERSION_STR)

    def feature_request_url(self) -> str:
        return developer.feature_request_url(self._system_info())

    def request_feature(self) -> None:
        """Open a new GitHub issue for an idea."""
        self.open_web(self.feature_request_url())
        self.statusBar().showMessage(tr("Opened a new feature request in your web browser"), 5000)

    def shortcuts_dialog(self):
        from .shortcuts import ShortcutsDialog
        return ShortcutsDialog(self)

    def show_shortcuts(self) -> None:
        self.shortcuts_dialog().exec_()

    def about(self) -> None:
        self._about_dialog().exec_()

    def _more_apps_dialog(self) -> QDialog:
        from PyQt5.QtWidgets import QFrame, QHBoxLayout, QPushButton
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("More Apps by {COMPANY}").format(COMPANY=developer.COMPANY))
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 14)
        lay.setSpacing(8)
        lay.addWidget(QLabel("<div style='font-size:13pt; font-weight:600'>{}</div>".format(
            tr("More apps for Linux from the developer of {app}").format(app=APP_NAME))))
        pal = self.palette()
        sub = theme.mix(pal.color(QPalette.Window), pal.color(QPalette.WindowText), 0.65).name()
        line = theme.mix(pal.color(QPalette.Window), pal.color(QPalette.WindowText), 0.15).name()
        for app in developer.OTHER_APPS:
            card = QFrame()
            card.setObjectName("app-card")
            card.setStyleSheet(f"QFrame#app-card {{ border: 1px solid {line}; border-radius: 8px; }}")
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 8, 12, 8)
            row.setSpacing(12)
            logo = QLabel()
            logo.setFixedSize(44, 44)
            logo.setPixmap(icons.other_app_icon(app.icon).pixmap(44, 44))
            row.addWidget(logo, 0, Qt.AlignVCenter)
            row.addWidget(self._link_label(
                f"<b>{app.name}</b><br><span style='color:{sub}'>{tr(app.summary)}</span>", wrap=False), 1)
            btn = QPushButton(tr("Learn More"))
            btn.clicked.connect(lambda _c=False, url=app.url: self.open_web(url))
            row.addWidget(btn, 0, Qt.AlignVCenter)
            lay.addWidget(card)
        bottom = QHBoxLayout()
        bottom.addWidget(self._link_label(f"<a href='{developer.ALL_APPS_URL}'>{tr('See all apps')}</a> · "
                                          f"<a href='{developer.DONATE_URL}'>{tr('Support the developer')}</a>",
                                          wrap=False))
        bottom.addStretch(1)
        close = QPushButton(tr("Close"))
        close.setDefault(True)
        close.clicked.connect(dlg.accept)
        bottom.addWidget(close)
        lay.addLayout(bottom)
        dlg.setMinimumWidth(560)
        return dlg

    def show_more_apps(self) -> None:
        self._more_apps_dialog().exec_()

    def _ok_to_close(self) -> bool:
        mode = next((m for m, a in self.act_close_modes.items() if a.isChecked()), "ask")
        if mode == "ask":
            return self.maybe_save()
        self._commit_editor()
        if mode == "save" and self.isWindowModified():
            return self.save()
        return True

    def closeEvent(self, event) -> None:
        if self.act_autosave_copy.isChecked():
            self._commit_editor()
            self.write_copy()      # before asking, so the copy has the latest changes
        if self._ok_to_close():
            self._watch(None)
            self.disk_timer.stop()
            self.info_timer.stop()
            self.recovery_timer.stop()
            self._drop_recovery()   # closed on purpose: the copy is not needed
            self._save_settings()
            if self._find_dialog is not None:
                self._find_dialog.close()
            if self._tree_search is not None:
                self._tree_search.close()
            event.accept()
        else:
            event.ignore()
