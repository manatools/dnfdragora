'''
dnfdragora is a graphical frontend based on rpmdragora implementation
that uses dnf as rpm backend, due to libyui python bindings dnfdragora
is able to comfortably behave like a native gtk or qt5 or ncurses application

License: GPLv3

Author:  Angelo Naselli <anaselli@linux.it>

@package dnfdragora
'''

import os
import sys
import platform
import datetime
import re
from functools import cmp_to_key
import manatools.aui.yui as MUI

#from manatools.aui import yui_common as YUI
import webbrowser
from html import escape
from queue import SimpleQueue, Empty
from enum import Enum
from inspect import ismethod
import libdnf5

#NOTE we need a glib.MainLoop in TUI and use threading for it
import threading
from gi.repository import GLib

import manatools.ui.helpdialog as helpdialog
import manatools.ui.common as common
import dnfdragora.basedragora
import dnfdragora.compsicons as compsicons
import dnfdragora.groupicons as groupicons
import dnfdragora.progress_ui as progress_ui
import dnfdragora.dialogs as dialogs
import dnfdragora.misc as misc
import dnfdragora.helpinfo as helpinfo
import dnfdragora.plugin_loader as plugin_loader

import dnfdragora.config
from dnfdragora import const

import gettext
import logging
logger = logging.getLogger('dnfdragora.ui')

class UIError(Exception):
  'Raise an Error from UI'
  def __init__(self, msg=None):
    self.msg = msg

  def __str__(self):
    if self.msg:
      return self.msg
    else:
      return ""

class DNFDragoraStatus(Enum):
    '''
    Enum
        STARTUP Starting
        LOCKING Lock requested
        CACHING_UPDATE Caching updates
        CACHING_INSTALLED Caching installed packages
        CACHING_AVAILABLE Caching available packages
        RUN_TRANSACTION Running transaction
        EXPIRE_CACHE Expire cache
        RESET_SESSION Reset session
        RELOAD_METADATA Reload metadata
        RUNNING Locked, normal running no requests
    '''
    STARTUP = 1
    LOCKING = 2
    CACHING_UPDATE = 3
    CACHING_INSTALLED = 4
    CACHING_AVAILABLE = 5
    RUN_TRANSACTION = 6
    EXPIRE_CACHE = 7
    RESET_SESSION = 8
    RELOAD_METADATA = 9
    RUNNING = 10



class PackageQueue:
    '''
    A Queue class to store selected packages/groups and the pending actions
    '''

    def __init__(self):
        self.packages = {}
        self._setup_packages()
        self.actions = {}


#QUEUE_PACKAGE_TYPES = {
#    'i': 'install',
#    'u': 'update',
#    'r': 'remove',
#    'o': 'obsolete',
#    'ri': 'reinstall',
#    'do': 'downgrade',
#    'li': 'localinstall'
#}
    def _setup_packages(self):
        for key in const.QUEUE_PACKAGE_TYPES:
            self.packages[key] = []

    def clear(self):
        del self.packages
        self.packages = {}
        self._setup_packages()
        self.actions = {}


    def get(self, action=None):
        if action is None:
            return self.packages
        else:
            return self.packages[action]

    def total(self):
        num = 0
        for key in const.QUEUE_PACKAGE_TYPES:
            num += len(self.packages[key])
        return num

    def add(self, pkg, action):
        """Add a package to queue"""
        pkg_id = pkg.pkg_id
        if pkg_id in self.actions.keys():
            old_action = self.actions[pkg_id]
            if old_action != action:
                self.packages[old_action].remove(pkg_id)
                if (pkg.installed and action != 'i' or not pkg.installed and action != 'r'):
                    self.packages[action].append(pkg_id)
                    self.actions[pkg_id] = action
                else:
                    del self.actions[pkg_id]
        else:
            self.packages[action].append(pkg_id)
            self.actions[pkg_id] = action

    def checked(self, pkg):
        '''
        returns if a package has to be checked in gui package-list
        '''
        pkg_id = pkg.pkg_id
        if pkg_id in self.actions.keys():
            return pkg.installed and self.actions[pkg_id] != 'r' or self.actions[pkg_id] != 'r'
        return pkg.installed

    def action(self, pkg):
        '''
        returns the action of the queued package or None if package is not queued
        '''
        pkg_id = pkg.pkg_id
        if pkg_id in self.actions.keys():
            return self.actions[pkg_id]
        return None

    def remove(self, pkg):
        """Remove package from queue"""
        pkg_id = pkg.pkg_id
        if pkg_id in self.actions.keys():
            action = self.actions[pkg_id]
            self.packages[action].remove(pkg_id)
            del self.actions[pkg_id]


#################
# class mainGui #
#################
class mainGui(dnfdragora.basedragora.BaseDragora):
    """
  Main UI controller for dnfdragora.

  It builds the AUI layout, handles frontend events, and bridges
  asynchronous backend (dnfdaemon) notifications to widgets.
    """

    _MAIN_WINDOW_DEFAULT_SIZE = (900, 600)
    _MAIN_WINDOW_MAXIMUM_SIZE = (7680, 4320)
    _SAVE_MAIN_WINDOW_SIZE_KEY = 'save_main_window_size'

    def __init__(self, options=None):
        '''
        constructor
        '''
        if options is None:
            options = {}

        self._status = DNFDragoraStatus.STARTUP
        self._beforeLockAgain = 20 # 20 x 500 ms = 10 sec
        self.running = False
        self.loop_has_finished = False
        self.options = options
        self.systemd_running = dialogs.is_systemd_running()
        self.infobar = None
        self.packageQueue = PackageQueue()
        self.toRemove = []
        self.toInstall = []
        self.itemList = {}
        self.appname = "dnfdragora"
        self._selPkg = None
        self.md_update_interval = 48 # check any 48 hours as default
        self.md_last_refresh_date = None
        self._runtime_option_managed = False
        self._download_events = {
          'in_progress' : 0,
          'downloads' : {}
        } # obsoletes _files_to_download and _files_downloaded
        # Track caching requests to avoid race conditions
        self._caching_filter_pending = None  # Which filter (installed, updates, available) is currently being requested
        self._caching_sequence = []          # Expected sequence of caching operations

        # Initialize plugin loader
        self._plugin_loader = plugin_loader.PluginLoader()
        self._plugins = []
        self._plugin_menu_items = {}

        self.packageActionValue = const.Actions.NORMAL
        # TODO... _package_name, _gpg_confirm imported from old event management
        # Try to remove them when fixing progress bar
        self._package_name = None
        self._action_name = None
        self._gpg_confirm = None
        # ...TODO
        self._transaction_tries = 0
        self._transaction_noreply_warned = False
        self._trans_dialog = None  # TransactionProgressDialog, active during RUN_TRANSACTION
        self._offline_finish_action_pending = None
        self._offline_finish_action_retries = 0
        self._offline_finish_action_retry_max = 30
        self._offline_transaction_running = False
        self._offline_transaction_prepared = False
        self.started_transaction = _('No transaction found')
        # {
        #   name-epoch_version-release.arch : { pkg: dnf-pkg, item: YItem}
        # }
        self.groupList = {}
        # {
        #    localized_name = { "item" : item, "name" : groupName }
        # }

        self.infoshown = {
            'updateinfo' : { 'title' : _("Update information"), 'show' : False },
            'files' : { 'title' : _("File list"), 'show' : False },
            'changelog' : { 'title' : _("Changelog"), 'show' : False },
            'requirements' : { 'title' : _("Requirements"), 'show' : False },
            }
        self.checkBoxColumn = 0
        self.use_comps = False
        self.group_icon_path = None
        self.images_path = '/usr/share/dnfdragora/images/'
        self.always_yes = False
        self.force_dist_sync = False
        self.allow_erasing = False
        self.save_main_window_size = True
        self.fuzzy_search = False
        self.newest_only = False
        self._search_nevra    = True   # search in package names/NEVRA   (with_nevra)
        self._search_provides = False  # search in provides               (with_provides)
        self._search_filenames= False  # search in all file paths         (with_filenames)
        self._search_binaries = False  # search in binary paths           (with_binaries)
        self._search_src      = False  # include source RPMs              (with_src)
        self._search_summary  = False  # search in summary, regexp only
        self._search_text = ''
        self._search_use_regexp = False
        self._search_repos  = []       # list of repo IDs to restrict search; [] = all
        self._available_repos = None  # lazy-loaded list of {'id':…,'name':…} dicts
        self._search_arches  = []       # list of arch strings to restrict search; [] = all
        self._available_arches = None  # lazy-loaded sorted list of arch strings
        self._search_icase   = True   # icase option: True = case-insensitive (daemon default)
        self._search_scope   = None   # None = use current filter_box; str = scope key
        self._search_what_type  = None  # daemon option name, e.g. 'whatprovides'; None = text search
        self._search_what_value = ''    # capability string for the what-search
        self._search_refresh_pending = False
        self.all_updates_filter = False
        self.log_enabled = False
        self.log_directory = None
        self.level_debug = False
        self.config = dnfdragora.config.AppConfig(self.appname)

        # settings from configuration file first
        self._configFileRead()

        self._log_missing_dir_warning = None
        if self.log_enabled:
          if self.log_directory:
            if not os.path.isdir(self.log_directory):
              print("WARNING: log directory '%s' does not exist; logging disabled" % self.log_directory)
              self._log_missing_dir_warning = self.log_directory
            else:
              log_filename = os.path.join(self.log_directory, "dnfdragora.log")
              if self.level_debug:
                misc.logger_setup(log_filename, loglvl=logging.DEBUG)
              else:
                misc.logger_setup(log_filename)
              print("Logging into %s, debug mode is %s"%(self.log_directory, ("enabled" if self.level_debug else "disabled")))
              logger.info("dnfdragora started")
        else:
           print("Logging disabled")

        # overrides settings from comand line
        if 'group_icons_path' in self.options.keys() :
            self.group_icon_path = self.options['group_icons_path']
        if 'images_path' in self.options.keys() :
            self.images_path = self.options['images_path']
        self.update_only = 'update_only' in self.options.keys()

        if self.use_comps and not self.group_icon_path:
            self.group_icon_path = '/usr/share/pixmaps/comps/'

        # Adding / as last har in the path if not present
        if not self.images_path.endswith('/'):
            self.images_path += "/"
        if self.group_icon_path and not self.group_icon_path.endswith('/'):
            self.group_icon_path += "/"

        app = MUI.YUI.app()
        if MUI.YUI.app().isTextMode():
          self.glib_loop = GLib.MainLoop()
          self.glib_thread = threading.Thread(target=self.glib_mainloop, args=(self.glib_loop,))
          self.glib_thread.start()

        # Set application metadata for about dialog and desktop integration
        app.application_name = self.appname
        app.version = const.VERSION
        app.license = 'GPLv3'
        app.description = _("dnfdragora is a DNF5 daemon frontend that works using GTK, ncurses and QT")
        app.authors = "<h3>%s</h3><ul><li>%s</li><li>%s</li></ul>"%(
                            _("Developers"),
                            "Angelo Naselli &lt;anaselli@linux.it&gt;",
                            "Neal   Gompa   &lt;ngompa13@gmail.com&gt;")
        app.logo =  self.images_path + "dnfdragora-logo.png"
        
        # Credits with HTML formatting from AUTHORS file
        app.credits = "<h3>%s</h3>" % _("Current developers and maintainers") + \
                      "<ul>" \
                      "<li>Angelo Naselli &lt;anaselli@linux.it&gt;</li>" \
                      "<li>Neal Gompa &lt;ngompa13@gmail.com&gt;</li>" \
                      "<li>Matteo Pasotti &lt;matteo.pasotti@gmail.com&gt;</li>" \
                      "</ul>" + \
                      "<h3>%s</h3>" % _("Translations") + \
                      "<ul>" \
                      "<li>Yuri Chornoivan &lt;yurchor@ukr.net&gt;</li>" \
                      "</ul>" + \
                      "<h3>%s</h3>" % _("Contributors") + \
                      "<ul>" \
                      "<li>Corey Farrell &lt;git@cfware.com&gt;</li>" \
                      "<li>Petr Leliaev &lt;petrleliaev@gmail.com&gt;</li>" \
                      "<li>Daniel Rusek &lt;mail@asciiwolf.com&gt;</li>" \
                      "<li>Björn Esser &lt;besser82@fedoraproject.org&gt;</li>" \
                      "</ul>"

        # GitHub links for repository and issue reporting
        app.information = "<h3>%s</h3>" % _("Project Links") + \
                          "<ul>" \
                          "<li><b>dnfdragora:</b> <a href='https://github.com/manatools/dnfdragora'>https://github.com/manatools/dnfdragora</a></li>" \
                          "<li><b>python-manatools (AUI):</b> <a href='https://github.com/manatools/python-manatools'>https://github.com/manatools/python-manatools</a></li>" \
                          "</ul>" + \
                          "<h3>%s</h3>" % _("Report Issues or Improvements") + \
                          "<ul>" \
                          "<li><b>dnfdragora:</b> <a href='https://github.com/manatools/dnfdragora/issues'>https://github.com/manatools/dnfdragora/issues</a></li>" \
                          "<li><b>python-manatools:</b> <a href='https://github.com/manatools/python-manatools/issues'>https://github.com/manatools/python-manatools/issues</a></li>" \
                          "</ul>"                

#

        dnfdragora.basedragora.BaseDragora.__init__(self, self.use_comps)

        # setup UI
        self._setupUI()

        self._enableAction(False)
        self.pbar_layout.setEnabled(True)

        if self._log_missing_dir_warning:
            common.warningMsgBox({
                'title': _("Logging directory not found"),
                'size': (400, 200),
                'text': _("The configured log directory <b>%s</b> does not exist.<br>"
                          "Logging is disabled for this session.<br>"
                          "Please update the log directory in "
                          "<i>Options &rarr; User preferences</i>.") % self._log_missing_dir_warning,
                'richtext': True,
            })

        try:
          self.backend
        except Exception as e:
            logger.error("Exception creating backend: %s", e)
            raise Exception(_("Error connecting to dnfdaemon service.\
                              \nPlease check that dnfdaemon is installed and running and try again.\
                              \n\nError details: %s") % str(e))

    def glib_mainloop(self, loop):
      '''
      thread function for glib main loop
      '''
      loop.run()

    def _configFileRead(self) :
        '''
        reads the configuration file and sets application data
        '''

        if self.config.systemSettings :
            settings = {}
            if 'settings' in self.config.systemSettings.keys() :
                settings = self.config.systemSettings['settings']

            if 'use_comps' in settings.keys() :
                self.use_comps = settings['use_comps']

            if 'always_yes' in settings.keys() :
                self.always_yes = settings['always_yes']

            if 'force_dist_sync' in settings.keys() :
              self.force_dist_sync = settings['force_dist_sync']

            if 'allow_erasing' in settings.keys() :
              self.allow_erasing = settings['allow_erasing']

            if 'log_directory' in settings.keys() :
              print("Warning logging must be set in user preferences, discarded")

            if 'log_level_debug' in settings.keys() :
              print("Warning logging must be set in user preferences, discarded")

            # config['settings']['path']
            path_settings = {}
            if 'path' in settings.keys():
                path_settings = settings['path']
            if 'group_icons' in path_settings.keys():
                self.group_icon_path = path_settings['group_icons']
            if 'images' in path_settings.keys():
                self.images_path = path_settings['images']

            # config['settings']['search']
            search = {}
            if 'search' in settings.keys():
                search = settings['search']
            if 'fuzzy_search' in search.keys():
                self.fuzzy_search = search['fuzzy_search']
            if 'newest_only' in search.keys():
                self.newest_only = search['newest_only']

            # all_updates force first running without user setting configured with the view
            # all packages and to_updates filter, fedora users coming from yumex-dnf are used to
            # get this view. Mageia and OpenMandriva Groups and All instead
            if 'all_updates' in settings.keys():
              self.all_updates_filter = settings['all_updates']

        # User preferences overriding
        user_settings = {}
        if self.config.userPreferences:
            if 'settings' in self.config.userPreferences.keys() :
                if self.config.userPreferences['settings'] is None:
                    self.config.userPreferences['settings'] = {}
                user_settings = self.config.userPreferences['settings']
                self.save_main_window_size = (
                    self._is_save_main_window_size_enabled())
                #### MetaData
                if 'metadata' in user_settings.keys():
                  metadata = user_settings['metadata']
                  if not isinstance(metadata, dict):
                    metadata = {}
                    user_settings['metadata'] = metadata
                  if 'update_interval' in metadata.keys():
                    self.md_update_interval = metadata['update_interval']
                  else:
                    self.md_update_interval = metadata['update_interval'] = 48
                  if 'last_update' in metadata.keys():
                    self.md_last_refresh_date =  metadata['last_update']
                else:
                  user_settings['metadata'] = {
                    'update_interval': self.md_update_interval, # 48 Default
                    'last_update': ''
                  }

                if 'force_dist_sync' in user_settings.keys():
                  self.force_dist_sync = user_settings['force_dist_sync']

                if 'allow_erasing' in user_settings.keys():
                  self.allow_erasing = user_settings['allow_erasing']

                #### Search
                if 'search' in user_settings.keys():
                    search = user_settings['search']
                    if 'newest_only' in search.keys():
                        self.newest_only = search['newest_only']
                    if 'fuzzy_search' in search.keys():
                        self.fuzzy_search = search['fuzzy_search']
                #### Logging
                if 'log' in user_settings.keys():
                  log = user_settings['log']
                  if 'enabled' in log.keys() :
                    self.log_enabled = log['enabled']
                  if self.log_enabled:
                    if 'directory' in log.keys() :
                        self.log_directory = log['directory']
                    else:
                        # No directory configured: fall back to home dir and
                        # persist it so the dialog and next startup reflect it.
                        self.log_directory = os.path.expanduser("~")
                        log['directory'] = self.log_directory
                    if 'level_debug' in log.keys() :
                        self.level_debug = log['level_debug']

        # Ensure settings/metadata always exist in userPreferences so that
        # callers never need to guard against missing or None sub-dicts.
        user_prefs = self.config.userPreferences
        if not isinstance(user_prefs.get('settings'), dict):
          user_prefs['settings'] = {}
        if not isinstance(user_prefs['settings'].get('metadata'), dict):
          user_prefs['settings']['metadata'] = {
            'update_interval': self.md_update_interval, # 48 Default
            'last_update': ''
          }

    def _is_save_main_window_size_enabled(self):
        """Return whether main-window size persistence is enabled."""
        preferences = self.config.userPreferences
        if not isinstance(preferences, dict):
            return True
        settings = preferences.get('settings') or {}
        if not isinstance(settings, dict):
            return True
        value = settings.get(self._SAVE_MAIN_WINDOW_SIZE_KEY)
        return value if isinstance(value, bool) else True

    def _set_save_main_window_size(self, enabled):
        """Update the main-window size persistence preference."""
        self.save_main_window_size = bool(enabled)
        preferences = self.config.userPreferences
        if not isinstance(preferences, dict):
            logger.error(
                "Cannot save main-window size preference: invalid preferences data")
            return
        settings = preferences.get('settings')
        if not isinstance(settings, dict):
            settings = {}
            preferences['settings'] = settings
        settings[self._SAVE_MAIN_WINDOW_SIZE_KEY] = self.save_main_window_size

    def _validate_main_window_size(self, value, available_screen=None):
        """Return a safe window size, or None when the saved value is invalid."""
        if not isinstance(value, dict):
            return None

        width = value.get('width')
        height = value.get('height')
        if (isinstance(width, bool) or not isinstance(width, int) or
                isinstance(height, bool) or not isinstance(height, int)):
            return None

        minimum_width, minimum_height = self._MAIN_WINDOW_DEFAULT_SIZE
        maximum_width, maximum_height = self._MAIN_WINDOW_MAXIMUM_SIZE
        if (width < minimum_width or height < minimum_height or
                width > maximum_width or height > maximum_height):
            return None

        if isinstance(available_screen, (tuple, list)) and len(available_screen) == 2:
            screen_width, screen_height = available_screen
            if (isinstance(screen_width, int) and
                    not isinstance(screen_width, bool) and
                    isinstance(screen_height, int) and
                    not isinstance(screen_height, bool) and
                    screen_width > 0 and screen_height > 0):
                if screen_width < minimum_width or screen_height < minimum_height:
                    return None
                width = min(width, screen_width, maximum_width)
                height = min(height, screen_height, maximum_height)

        return width, height

    def _initial_main_window_size(self, available_screen=None):
        """Return the persisted main-window size, or the current default."""
        if not self._is_save_main_window_size_enabled():
            return self._MAIN_WINDOW_DEFAULT_SIZE
        preferences = self.config.userPreferences
        if not isinstance(preferences, dict):
            return self._MAIN_WINDOW_DEFAULT_SIZE
        view = preferences.get('view') or {}
        if not isinstance(view, dict):
            return self._MAIN_WINDOW_DEFAULT_SIZE
        size = self._validate_main_window_size(
            view.get('main_window_size'), available_screen)
        return size or self._MAIN_WINDOW_DEFAULT_SIZE

    def _available_screen_size(self):
        """Return the available primary screen size when the backend exposes it."""
        try:
            backend = MUI.YUI.backend()
            ui = MUI.YUI.ui()
            backend_name = getattr(backend, 'value', backend)

            if backend_name == 'qt':
                qapp = getattr(ui, '_qapp', None)
                screen = qapp.primaryScreen() if qapp is not None else None
                if screen is not None:
                    geometry = screen.availableGeometry()
                    return int(geometry.width()), int(geometry.height())

            if backend_name == 'gtk':
                from gi.repository import Gdk
                display = Gdk.Display.get_default()
                monitors = display.get_monitors() if display is not None else None
                if monitors is not None and monitors.get_n_items() > 0:
                    monitor = monitors.get_item(0)
                    geometry = monitor.get_geometry()
                    return int(geometry.width), int(geometry.height)

            if backend_name in ('ncurses', 'web'):
                return None
        except Exception:
            logger.warning(
                "Unable to determine available screen size; using the absolute size cap",
                exc_info=True)
        return None

    def _setupUI(self) :
        '''
            setup main dialog
        '''
        MUI.YUI.app().setApplicationTitle(_("Software Management - dnfdragora"))

        self.icon = "dnfdragora" #self.images_path + "dnfdragora.png"
        MUI.YUI.app().setApplicationIcon(self.icon)
        # Wayland/Plasma: tell the compositor which .desktop file represents this
        # window so the task manager shows the correct icon and application name.
        MUI.YUI.app().desktop_file_name = "org.mageia.dnfdragora"

        
        self.factory = MUI.YUI.widgetFactory()

        ### MAIN DIALOG ###
        self.dialog = self.factory.createMainDialog()

        available_screen = self._available_screen_size()
        window_size = self._initial_main_window_size(available_screen)
        view_preferences = self.config.userPreferences.get('view')
        saved_size = (
            view_preferences.get('main_window_size')
            if isinstance(view_preferences, dict) else None)
        if (self._is_save_main_window_size_enabled() and
                saved_size is not None and
                self._validate_main_window_size(
                    saved_size, available_screen) is None):
            logger.warning("Ignoring invalid saved main window size: %r", saved_size)

        # Enforce a comfortable minimum size so the window opens with enough
        # space for the group tree, the full package table, and the description
        # pane.  Units are PIXELS: 900×600 is comfortable on a 1080p display.
        min_size = self.factory.createMinSize(
           self.dialog,
           self._MAIN_WINDOW_DEFAULT_SIZE[0],
           self._MAIN_WINDOW_DEFAULT_SIZE[1])
        vbox = self.factory.createVBox(min_size)
        self.dialog.setSize(window_size[0], window_size[1])

        hbox_menubar = self.factory.createHBox(vbox)

        #Line for logo and title
        #hbox_iconbar  = self.factory.createHBox(vbox)
        #head_align_left  = self.factory.createLeft(hbox_iconbar)
        #hbox_iconbar     = self.factory.createHBox(head_align_left)
        #self.factory.createImage(hbox_iconbar, self.logo)

        #self.factory.createHeading(hbox_iconbar, _("Software Management"))

        hbox_top = self.factory.createHBox(vbox)
        #hbox_middle = self.factory.createHBox(vbox)
        hbox_bottom = self.factory.createPaned(vbox, MUI.YUIDimension.YD_VERT)
        hbox_middle = self.factory.createPaned(hbox_bottom, MUI.YUIDimension.YD_HORIZ)
        #hbox_bottom = self.factory.createHBox(vbox)
        self.pbar_layout = self.factory.createHBox(vbox)
        hbox_footbar = self.factory.createHBox(vbox)

        # Package browsing area (tree + table): 70 % of vertical space.
        # Info / description area: 30 % — more than the old 33/67 split
        # expressed differently to give text room to display 3-4 lines.
        hbox_middle.setWeight(MUI.YUIDimension.YD_VERT, 70)
        hbox_bottom.setWeight(MUI.YUIDimension.YD_VERT, 30)
        if hasattr(hbox_middle, 'setStretchable'):
          hbox_middle.setStretchable(MUI.YUIDimension.YD_VERT, True)
        if hasattr(hbox_bottom, 'setStretchable'):
          hbox_bottom.setStretchable(MUI.YUIDimension.YD_VERT, True)

        #######
        foot_align_left = self.factory.createLeft(hbox_footbar)
        foot_align_right = self.factory.createRight(hbox_footbar)
        hbox_footbar = self.factory.createHBox(foot_align_left)
        right_footbar = self.factory.createHBox(foot_align_right)
        #######

        self.menu_layout = hbox_menubar
        self.top_layout = hbox_top
        self.middle_layout = hbox_middle
        self.bottom_layout = hbox_bottom
        self.footbar_layout = hbox_footbar


        # Tree for groups
        self.tree = self.factory.createTree(hbox_middle, "")
        self.tree.setWeight(MUI.YUIDimension.YD_HORIZ, 30)
        self.tree.setWeight(MUI.YUIDimension.YD_VERT, 60)
        if hasattr(self.tree, 'setStretchable'):
          self.tree.setStretchable(MUI.YUIDimension.YD_VERT, True)
        self.tree.setNotify(True)        

        packageList_header = MUI.YTableHeader()
        columns = [ _('Name'), _('Summary'), _('Version'), _('Release'), _('Arch'), _('Size')]

        checkboxed = True
        packageList_header.addColumn("", checkboxed, alignment=MUI.YAlignmentType.YAlignCenter)
        for col in (columns):
            packageList_header.addColumn(col, not checkboxed)

        if not self.update_only:
            packageList_header.addColumn(_("Status"), not checkboxed)

        self.packageList = self.factory.createTable(hbox_middle, packageList_header)
        self.packageList.setWeight(MUI.YUIDimension.YD_HORIZ, 70)
        self.packageList.setWeight(MUI.YUIDimension.YD_VERT, 60)
        if hasattr(self.packageList, 'setStretchable'):
          self.packageList.setStretchable(MUI.YUIDimension.YD_VERT, True)
        self.packageList.setHelpText(_("Package list"))
        #self.packageList.setImmediateMode(True)

        self.filters = {
            'all' : {'title' : _("All")},
            'installed' : {'title' : _("Installed")},
            'not_installed' : {'title' : _("Not installed")},
            'to_update' : {'title' : _("To update")},
            'GUI': {'title': _("Desktop Applications")},
        }
        ordered_filters = [ 'all', 'installed', 'to_update', 'not_installed', 'GUI' ]
        if platform.machine() == "x86_64" :
            # NOTE this should work on other architectures too, but maybe it
            #      is a nonsense, at least for i586
            self.filters['skip_other'] = {'title' : _("Show %s and noarch only") % platform.machine()}
            ordered_filters.append('skip_other')

        # TODO add backports
        self.views = {
            'all' : {'title' : _("All")},
            'groups' : {'title' : _("Groups")},
        }
        ordered_views = [ 'groups', 'all' ]

        self.view_box = self.factory.createComboBox(hbox_top,"")
        self.view_box.setHelpText(_("Grouping packages"))
        itemColl = []

        view = {}
        settings = {}
        if self.config.userPreferences:
            settings = self.config.userPreferences.get('settings') or {}
            view = self.config.userPreferences.get('view') or {}
            if 'show updates at startup' in settings.keys() :
                if settings['show updates at startup'] :
                    view['filter'] = 'to_update'
            if 'do not show groups at startup' in settings.keys() :
                if settings['do not show groups at startup'] :
                    view['show'] = 'all'
            if 'always_yes' in settings.keys() :
                self.always_yes = settings['always_yes']

        show_item = 'all' if self.update_only else \
          view['show'] if 'show' in view.keys() else 'groups'

        for v in ordered_views:
            item = MUI.YItem(self.views[v]['title'])
            if show_item == v :
                item.setSelected(True)
            # adding item to views to find the item selected
            self.views[v]['item'] = item
            itemColl.append(item)

        self.view_box.addItems(itemColl)
        self.view_box.setNotify(True)
        self.view_box.setEnabled(not self.update_only)

        self.filter_box = self.factory.createComboBox(hbox_top,"")
        self.filter_box.setHelpText(_("Filtering packages"))
        itemColl.clear()

        filter_item = 'to_update' if self.all_updates_filter or self.update_only \
          else view['filter'] if 'filter' in view.keys() else 'all'

        for f in ordered_filters:
            item = MUI.YItem(self.filters[f]['title'])
            if filter_item == f:
                item.setSelected(True)
            # adding item to filters to find the item selected
            self.filters[f]['item'] = item
            itemColl.append(item)

        self.filter_box.addItems(itemColl)
        self.filter_box.setNotify(True)
        self.filter_box.setEnabled(not self.update_only)

        # Visual separator: push search buttons to the right
        self.factory.createHStretch(hbox_top)

        # Search-result indicator: hidden (empty text) when not in search mode.
        self._search_info_label = self.factory.createLabel(hbox_top, "")

        self.find_button = self.factory.createIconButton(hbox_top, 'edit-find', _("&Search"))
        self.find_button.setHelpText(_("Open search dialog"))

        self.reset_search_button = self.factory.createIconButton(hbox_top, 'edit-clear', _("&Clear search"))
        self.reset_search_button.setHelpText(_("Clear current search"))

        self.info = self.factory.createRichText(hbox_bottom,"")
        # Weights are relative to the sibling pane: 30 here against the 70 of
        # hbox_middle gives the package browsing area 70 % of the height.
        self.info.setWeight(MUI.YUIDimension.YD_VERT, 30)
        self.info.setStretchable(MUI.YUIDimension.YD_VERT, True)
        self.info.setStretchable(MUI.YUIDimension.YD_HORIZ, True)
        
        self.infobar = progress_ui.ProgressBar(self.dialog, self.pbar_layout)        

        self.applyButton = self.factory.createPushButton(hbox_footbar, _("&Apply"))
        self.applyButton.setWeight(MUI.YUIDimension.YD_HORIZ,1)
        self.applyButton.setEnabled(False)

        self.checkAllUpdateButton = self.factory.createIconButton(hbox_footbar, 'edit-select-all', _("Sel&ect all"))
        self.checkAllUpdateButton.setWeight(MUI.YUIDimension.YD_HORIZ,1)
        self.checkAllUpdateButton.setHelpText(_("Select all the update packages"))
        self.checkAllUpdateButton.setEnabled(False)
        spacing = self.factory.createHStretch(hbox_footbar)

        spacing = self.factory.createHStretch(right_footbar)
        self.quitButton = self.factory.createIconButton(right_footbar, 'application-exit', _("&Quit"))
        self.quitButton.setWeight(MUI.YUIDimension.YD_HORIZ,1)
        self.quitButton.setHelpText(_("Quit the application"))

        ### BEGIN Menus #########################
        if (hasattr(self.factory, 'createMenuBar') and ismethod(getattr(self.factory, 'createMenuBar'))):
            logger.info("System has createMenuBar, using menubar")
            self.menubar = self.factory.createMenuBar(hbox_menubar)

            # building File menu
            # def addMenu(self, label: str="", icon_name: str = "", menu: YMenuItem = None) -> YMenuItem:
            # ef addItem(self, menu: YMenuItem, label: str, icon_name: str = "", enabled: bool = True) -> YMenuItem:
            mItem = self.menubar.addMenu(label=_("&File"))
            self.fileMenu = {
                'menu_name' : mItem,
                'reset_sel' : self.menubar.addItem(mItem, _("Reset the selection")),
                'reload'    : self.menubar.addItem(mItem, _("Refresh Metadata")),
                'repos'     : self.menubar.addItem(mItem, _("Repositories")),
                'sep0'      : mItem.addSeparator(),
                'quit'      : self.menubar.addItem(mItem, _("&Quit"), "application-exit"),
            }

            # building Actions menu
            mItem = self.menubar.addMenu(_("&Actions"))
            self.ActionMenu = {
                 'menu_name' : mItem,
                 'actions'   : self.menubar.addItem(mItem, _("&Action on packages")),
                 'update_all' : self.menubar.addItem(mItem, _("&Update All"), enabled=False),
                 'history'   : self.menubar.addItem(mItem, _("&History")),
                'advisory_information' : self.menubar.addItem(mItem, _("Advisory information")),
            }
            if self.systemd_running:
              self.ActionMenu['system_upgrade'] = self.menubar.addItem(mItem, _("System upgrade"))
              self.ActionMenu['offline_transactions'] = self.menubar.addItem(mItem, _("Offline transactions"))

            # building Options menu
            mItem = self.menubar.addMenu(_("&Options"))
            self.optionsMenu = {
                'menu_name'  : mItem,
                'user_prefs' : self.menubar.addItem(mItem, _("User preferences")),
            }

            # Load and build Plugins menu if any plugins are available
            self._load_plugins()
            if self._plugins:
                mItem = self.menubar.addMenu(_("E&xtra"))
                self.pluginMenu = {
                    'menu_name': mItem,
                }
                for plugin in self._plugins:
                    # Use plugin icon if available, otherwise no icon
                    icon_name = plugin.icon_name if plugin.icon_name else ""
                    self.pluginMenu[plugin.name] = self.menubar.addItem(
                        mItem, plugin.name, icon_name
                    )
                    self._plugin_menu_items[self.pluginMenu[plugin.name]] = plugin
            else:
                self.pluginMenu = {}

            # build Help menu
            mItem = self.menubar.addMenu(_("&Help"))
            self.helpMenu = {
                'menu_name': mItem,
                'help'     : self.menubar.addItem(mItem, _("Manual")),
                'sep0'     : mItem.addSeparator(),
                'about'    : self.menubar.addItem(mItem, _("&About"), 'dnfdragora'),
            }
            
            self.menubar.rebuildMenus()
        ### END Menus #########################
    
    def _enableAction(self, value=True):
      '''
      disable ui actions but let's allow to quit
      '''
      self.menu_layout.setEnabled(value)
      self.top_layout.setEnabled(value)
      self.middle_layout.setEnabled(value)
      self.bottom_layout.setEnabled(value)
      self.footbar_layout.setEnabled(value)

    def _setStatusToItem(self, pkg, item, emit_changed=False) :
        '''
        set the status of the given package to the item so that it is shown on package list
        '''
        if self.update_only:
            return

        cellNum = item.cellCount()
        cell= item.cell(cellNum-1)
        icon = None

        status = self.packageQueue.action(pkg)
        if status:
            icon = self.images_path + const.QUEUE_PACKAGE_TYPES[status] +".png"
        else:
            #not queued
            if pkg.is_update:
                status = _("update")
                icon = self.images_path + "update.png"
            elif pkg.installed and self.backend.protected(pkg) :
                status = _("locked")
                icon = self.images_path + "protected.png"
            elif pkg.installed :
                status = _("installed")
                icon = self.images_path + "installed.png"
            else:
                status = ""
                icon = self.images_path + "available.png"
        if icon:
          cell.setLabel(status)
          cell.setIconName(icon)
          # AUI table updates automatically; no explicit cellChanged needed

    def _selectedPackage(self) :
        '''
        gets the selected package from package list, if any, and return the
        related package as DnfPackage
        '''
        selected_pkg = None
        sel = self.packageList.selectedItem()
        if sel :
            for pkg_name in self.itemList:
                if (self.itemList[pkg_name]['item'] == sel) :
                    selected_pkg = self.itemList[pkg_name]['pkg']
                    break

        return selected_pkg

    def _createCBItem(self, checked, pkg_name, pkg_summary, pkg_version, pkg_release, pkg_arch, pkg_sizeM):
        '''
        create a YCBTableItem with given data and return it
        Note that it also disowns either cells or item itself
        '''
        # produce string-sortable version of pkg_sizeM: the sizes are in KB, assume largest
        # package size <100G ie left-pad with O's to 8 digits (not counting decimals)
        digitsNeeded = 8
        sizePadded = pkg_sizeM
        # strip trailing K
        if sizePadded.endswith('K'):
            sizePadded = sizePadded[:-1]
        else:
            logger.warning('while building sizePadded, no trailing K in %s , why? proceeding anyways', pkg_sizeM)
        (sizeInt, decMark, decimals) = sizePadded.partition('.')
        sizeIntPadded = sizeInt.rjust(digitsNeeded, '0')
        sizePadded = sizeIntPadded + decMark + decimals
        item = MUI.YTableItem()
        item.addCell(bool(checked))
        item.addCell(str(pkg_name))
        item.addCell(str(pkg_summary))
        item.addCell(str(pkg_version))
        item.addCell(str(pkg_release))
        item.addCell(str(pkg_arch))
        size_cell = MUI.YTableCell(pkg_sizeM, "", sizePadded)
        item.addCell(size_cell)
        return item

    def _fillPackageList(self, groupName=None, filter="all") :
        '''
        fill package list filtered by group if groupName is given,
        and checks installed packages.
        Special value for groupName 'All' means all packages
        Available filters are:
        all, installed, not_installed, to_update, GUI and skip_other
        '''
        sel_pkg = self._selectedPackage()
        # reset info view
        # TODO self.info.setValue("")

        MUI.YUI.app().busyCursor()

        self.itemList = {}
        # {
        #   name-epoch_version-release.arch : { pkg: dnf-pkg, item: YItem}
        # }
        group_packages = set()
        if self.use_comps and groupName and (groupName != 'All'):
            # Get packages from group once and use O(1) membership checks.
            try:
                group_packages = set(self.backend.GetGroupPackageNames(groupName, sync=True) or [])
            except Exception as error:
                logger.exception("Failed to load package names for comps group '%s': %s", groupName, error)

        machine_arch = platform.machine()

        gui_packages = []
        if filter == 'GUI':
          gui_packages = self._getGUIPackages()

        def _is_package_in_selected_group(pkg):
            """Return True when package belongs to selected group or no group filter is active."""
            if not groupName:
                return True
            if groupName == 'All':
                return True
            if self.use_comps:
                return pkg.name in group_packages
            try:
                groups_pkg = self.backend.get_groups_from_package(pkg) or []
            except Exception as error:
                logger.exception("Cannot read groups for package '%s': %s", pkg.name, error)
                return False
            return groupName in groups_pkg

        if filter == 'all' or filter == 'to_update' or filter == 'skip_other':
            updates = self.backend.get_packages('updates')
            for pkg in updates :
                insert_items = _is_package_in_selected_group(pkg)

                if insert_items :
                    skip_insert = (filter == 'skip_other' and not (pkg.arch == 'noarch' or pkg.arch == machine_arch))
                    if not skip_insert :
                        item = self._createCBItem(self.packageQueue.checked(pkg),
                                           pkg.name,
                                           pkg.summary,
                                           pkg.version,
                                           pkg.release,
                                           pkg.arch,
                                           pkg.sizeM)
                        pkg_name = pkg.fullname
                        if sel_pkg :
                            if sel_pkg.fullname == pkg_name :
                                item.setSelected(True)
                        self.itemList[pkg_name] = {
                            'pkg' : pkg, 'item' : item
                            }
                        if not self.update_only:
                            item.addCell(" ")
                            self._setStatusToItem(pkg,item)

        if filter == 'all' or filter == 'installed' or filter == 'skip_other':
            installed = self.backend.get_packages('installed')
            for pkg in installed :
                insert_items = _is_package_in_selected_group(pkg)

                if insert_items :
                    skip_insert = (filter == 'skip_other' and not (pkg.arch == 'noarch' or pkg.arch == machine_arch))
                    if not skip_insert :
                        item = self._createCBItem(self.packageQueue.checked(pkg),
                                           pkg.name,
                                           pkg.summary,
                                           pkg.version,
                                           pkg.release,
                                           pkg.arch,
                                           pkg.sizeM)
                        pkg_name = pkg.fullname
                        if sel_pkg :
                            if sel_pkg.fullname == pkg_name :
                                item.setSelected(True)
                        self.itemList[pkg_name] = {
                            'pkg' : pkg, 'item' : item
                            }
                        if not self.update_only:
                            item.addCell(" ")
                            self._setStatusToItem(pkg,item)

        if filter == 'all' or filter == 'not_installed' or filter == 'skip_other':
            installed_pkgs = {}
            if self.packageActionValue == const.Actions.DOWNGRADE:
               installed = self.backend.get_packages('installed')
               installed_pkgs = {p.name:p for p in installed}

            available = self.backend.get_packages('available')
            for pkg in available :
                insert_items = _is_package_in_selected_group(pkg)
                # if looking for downgrade we must add only the available that are installed and not upgrades
                if self.packageActionValue == const.Actions.DOWNGRADE:
                  if pkg.name not in installed_pkgs:
                    insert_items = False
                  elif pkg.fullname >= installed_pkgs[pkg.name].fullname:
                     insert_items = False

                if insert_items :
                    skip_insert = (filter == 'skip_other' and not (pkg.arch == 'noarch' or pkg.arch == machine_arch))
                    if not skip_insert :
                        item = self._createCBItem(self.packageQueue.checked(pkg),
                                           pkg.name,
                                           pkg.summary,
                                           pkg.version,
                                           pkg.release,
                                           pkg.arch,
                                           pkg.sizeM)
                        pkg_name = pkg.fullname
                        if sel_pkg :
                            if sel_pkg.fullname == pkg_name :
                                item.setSelected(True)
                        self.itemList[pkg_name] = {
                            'pkg' : pkg, 'item' : item
                            }
                        if not self.update_only:
                            item.addCell(" ")
                            self._setStatusToItem(pkg,item)

        if filter == 'GUI':
          for pkg in gui_packages:
            insert_items = _is_package_in_selected_group(pkg)
            if insert_items:
              item = self._createCBItem(self.packageQueue.checked(pkg),
                          pkg.name,
                          pkg.summary,
                          pkg.version,
                          pkg.release,
                          pkg.arch,
                          pkg.sizeM)
              pkg_name = pkg.fullname
              if sel_pkg:
                if sel_pkg.fullname == pkg_name:
                  item.setSelected(True)
              self.itemList[pkg_name] = {
                'pkg': pkg, 'item': item
                }
              if not self.update_only:
                item.addCell(" ")
                self._setStatusToItem(pkg, item)

        keylist = sorted(self.itemList.keys())
        v = []
        for key in keylist :
            item = self.itemList[key]['item']
            v.append(item)

        #NOTE workaround to get YItemCollection working in python
        itemCollection = v

        #self.packageList.startMultipleChanges()
        # cleanup old changed items since we are removing all of them
        #self.packageList.setChangedItem(None)
        self.packageList.deleteAllItems()
        self.packageList.addItems(itemCollection)
        #self.packageList.doneMultipleChanges()
        MUI.YUI.app().normalCursor()

    def _viewNameSelected(self):
        '''
        return the view_box name index from the selected view
        '''
        sel = self.view_box.selectedItem()
        view = 'groups'
        ordered_views = [ 'groups', 'all' ]
        for v in ordered_views:
            if self.views[v]['item'] == sel :
                return v

        return view

    def _filterNameSelected(self) :
        '''
        return the filter name index from the selected filter e.g.
        'all', 'installed', 'to_update', 'not_installed' or 'skip other'
        '''
        filter = 'all'
        sel = self.filter_box.selectedItem()
        if sel:
            for k in self.filters.keys():
                if self.filters[k]['item'] == sel:
                    return k

        return filter

    def _updateSearchState(self):
        """Reflect the current search state in the main UI:

        - Disable filter_box while a search is active (scope is owned by SearchDialog).
        - Re-enable filter_box when search is cleared.
        - Update the search-info label so the user knows they are viewing search results.
        """
        is_searching = bool(self._search_text) or bool(self._search_what_value)
        try:
            if not self.update_only:
                self.filter_box.setEnabled(not is_searching)
        except Exception:
            pass
        try:
          if is_searching:
            if self._search_refresh_pending:
              self._search_info_label.setLabel(
                _("[ Refreshing search: %s ]") % self._search_text
                if self._search_text
                else _("[ Refreshing dependency search: %s ]") % self._search_what_value)
            else:
              self._search_info_label.setLabel(
                _("[ Search: %s ]") % self._search_text
                if self._search_text
                else _("[ Dependency search: %s ]") % self._search_what_value)
          else:
            self._search_info_label.setLabel("")
        except Exception:
          pass

    def _invalidate_search_results(self):
        """Drop visible search results until the backend search is run again."""
        if not (self._search_text or self._search_what_value):
            self._search_refresh_pending = False
            return

        logger.debug("Invalidating visible search results while session/cache is refreshed")
        self._search_refresh_pending = True
        self.itemList = {}
        self._selPkg = None
        try:
            self.packageList.deleteAllItems()
        except Exception:
            pass
        try:
            self.info.setValue("")
        except Exception:
            pass
        try:
            self.applyButton.setEnabled(False)
        except Exception:
            pass
        self._updateSearchState()

    def _selectFilterItem(self, scope_key: str):
        """Programmatically select a filter_box item given a daemon scope key.

        Maps daemon scope strings ('all','installed','available','upgrades','upgradable')
        back to the internal filter_box key, then selects the corresponding YItem.
        Falls back silently if the key is not present in the current filter set.

        """
        _scope_to_filter = {
            'all'        : 'all',
            'installed'  : 'installed',
            'available'  : 'not_installed',
            'upgrades'   : 'to_update',
            'upgradable' : 'to_update',
        }
        filter_key = _scope_to_filter.get(scope_key, 'all')
        try:
            item = self.filters.get(filter_key, {}).get('item')
            if item is not None:
                self.filter_box.setNotify(False)
                try:
                    self.filter_box.selectItem(item, True)
                finally:
                    self.filter_box.setNotify(True)
        except Exception:
            pass

    def _groupNameFromItem(self, group, treeItem) :
        '''
        return the group name to be used for a search by group
        '''
        # TODO check type MUI.YTreeItem?
        for g in group.keys() :
            if g == 'name' or g == 'item' :
                continue
            node = group.get(g, {})
            item = node.get('item')
            if item == treeItem :
                return node.get('name')
            elif item and item.hasChildren():
                gName = self._groupNameFromItem(node, treeItem)
                if gName :
                    return gName

        return None

    def _getGUIPackages(self):
        """Return packages providing application() for the GUI filter."""
        try:
            gui_options = {
                'scope': 'all',
                'whatprovides': ['application()'],
            }
            gui_pkg_ids = self.backend.Search(gui_options, sync=True)
            return self.backend.make_pkg_object_with_attr(gui_pkg_ids)
        except Exception as error:
            logger.exception("Failed to fetch GUI packages (Provides: application()): %s", error)
            return []

    def _collect_groups_for_tree(self, view_name, filter_name):
        """Return normalized group names for the left tree according to view and filter."""
        if view_name == 'all':
            return ['All']

        if filter_name == 'to_update':
            logger.debug("Collecting groups from update packages")
            package_scope = 'updates'
        elif filter_name == 'installed':
            logger.debug("Collecting groups from installed packages")
            package_scope = 'installed'
        elif filter_name == 'not_installed':
            logger.debug("Collecting groups from available packages")
            package_scope = 'available'
        elif filter_name == 'GUI':
            logger.debug("Collecting groups from GUI packages")
            package_scope = 'GUI'
        else:
            logger.debug("Collecting all groups from backend cache")
            try:
                return sorted(g for g in (self.backend.get_groups() or []) if isinstance(g, str) and g)
            except Exception as error:
                logger.exception("Cannot read group cache from backend: %s", error)
                return []

        packages = []
        if filter_name == 'GUI':
            packages = self._getGUIPackages()
        else:
            try:
                packages = self.backend.get_packages(package_scope)
            except Exception as error:
                logger.exception("Cannot load packages for scope '%s': %s", package_scope, error)
                return []

        if self.use_comps:
            pkg_names = [pkg.name for pkg in packages if getattr(pkg, 'name', None)]
            if not pkg_names:
                return []
            try:
                groups = self.backend.GetGroupsFromPackage(pkg_names, sync=True) or []
            except Exception as error:
                logger.exception("Cannot map comps groups from %d packages: %s", len(pkg_names), error)
                return []
            return sorted(g for g in groups if isinstance(g, str) and g)

        group_set = set()
        for pkg in packages:
            try:
                package_groups = self.backend.get_groups_from_package(pkg) or []
            except Exception as error:
                logger.exception("Cannot map groups for package '%s': %s", getattr(pkg, 'name', '<unknown>'), error)
                continue
            for grp in package_groups:
                if isinstance(grp, str) and grp:
                    group_set.add(grp)

        return sorted(group_set)

    def _rebuildPackageListWithSearchGroup(self):
      '''
      Next code is used to check if the package list must be rebuilt in
      the case of an active search result
      '''
      rebuild_package_list = False
      search_string = self._search_text
      if search_string or (self._search_what_type and self._search_what_value):
        # Search is active and tree is hidden; re-run the search.
        rebuild_package_list = not self._searchPackages()
      else:
        sel = self.tree.selectedItem()
        if sel :
          group = self._groupNameFromItem(self.groupList, sel)
          rebuild_package_list = True
        elif self._viewNameSelected() == 'all':
          rebuild_package_list = True
      return rebuild_package_list

    def _set_tree_visible(self, show: bool):
        '''Show or hide the group tree pane. Does not fill the tree when hiding.'''
        if hasattr(self, 'tree') and self.tree is not None:
            self.tree.setVisible(show)

    def _fillGroupTree(self) :
        '''
        fill the group tree, look for the retrieved groups and set their icons
        from groupicons module
        '''

        self.groupList = {}
        rpm_groups = []
        MUI.YUI.app().busyCursor()
        try:
            view = self._viewNameSelected()
            filter_name = self._filterNameSelected()

            if view == 'all':
                self._set_tree_visible(False)
                return

            self._set_tree_visible(True)
            rpm_groups = self._collect_groups_for_tree(view, filter_name)

            if not rpm_groups:
                logger.info("No groups found for view='%s' filter='%s'; using Empty placeholder", view, filter_name)
                rpm_groups = ['Empty']

            groups = self.gIcons.groups

            for group_path in rpm_groups:
                # Build tree path X/Y/Z...
                currG = groups
                currT = self.groupList
                subGroups = [part for part in group_path.split("/") if part]
                parentItem = None
                fullGroupName = None

                if not subGroups:
                    logger.debug("Skipping invalid empty group path: '%s'", group_path)
                    continue

                for subgroup in subGroups:
                    fullGroupName = subgroup if fullGroupName is None else "%s/%s" % (fullGroupName, subgroup)
                    icon = self.gIcons.icon(fullGroupName)

                    if subgroup in currG:
                        currG = currG[subgroup]
                        title = currG.get("title", subgroup)
                        if title in currT:
                            currT = currT[title]
                            parentItem = currT.get("item")
                        else:
                            item = MUI.YTreeItem(parent=parentItem, label=title, icon_name=icon) if parentItem else MUI.YTreeItem(label=title, icon_name=icon)
                            currT[title] = {"item": item, "name": fullGroupName}
                            currT = currT[title]
                            parentItem = item
                    else:
                        # Group is not in our predefined metadata; keep backend-provided label.
                        if subgroup in currT:
                            currT = currT[subgroup]
                            parentItem = currT.get("item")
                        else:
                            item = MUI.YTreeItem(parent=parentItem, label=subgroup, icon_name=icon) if parentItem else MUI.YTreeItem(label=subgroup, icon_name=icon)
                            currT[subgroup] = {"item": item, "name": fullGroupName}
                            currT = currT[subgroup]
                            parentItem = item

            logger.debug("Found %d groups for tree", len(rpm_groups))

            keylist = sorted(self.groupList.keys())
            items = []
            for key in keylist:
                group_item = self.groupList[key].get('item')
                if group_item:
                    items.append(group_item)

            if items:
                items[0].setSelected(True)

            #self.tree.startMultipleChanges()
            self.tree.deleteAllItems()
            #self.tree.doneMultipleChanges()
            self.tree.addItems(items)
        finally:
            MUI.YUI.app().normalCursor()


    def _formatLink(self, description, url) :
        '''
        @param description: Description to be shown as link
        @param url: to be reach when click on $description link
        returns href string to be published
        '''
        webref = '<a href="%s">%s</a>'%(url, description)

        return webref

    def _setInfoOnWidget(self, pkg) :
        """
        writes package description into info widget
        """
        self.info.setValue("")
        if pkg :
            missing = _("Missing information")
            description = escape(pkg.description).replace("\n", "<br>") if pkg.description else ''
            s = "<h2> %s - %s </h2>%s" %(pkg.name, pkg.summary, description)
            s += "<br>"
            if pkg.is_update :
                s+= '<br><b>%s</b>'%self._formatLink(self.infoshown['updateinfo']['title'], 'updateinfo')
                s += "<br>"
                if self.infoshown['updateinfo']["show"]:
                    advisory = pkg.updateinfo
                    # chosen attributes: ['advisoryid', 'name', 'title', 'description', 'type', 'severity'. 'message']
                    if advisory and len(advisory) > 0:
                        s+= '<b>%s</b>: %s'%(advisory[0]['advisoryid'], escape(advisory[0]['title']).replace("\n", "<br>"))
                        s += "<br>"
                        s += '<b>%s</b>'%escape(advisory[0]['title']).replace("\n", "<br>")
                        s += "<br>"
                        s += escape(advisory[0]['description']).replace("\n", "<br>")
                        s += "<br>"
                        s += '%s: <b>%s</b> - %s: <b>%s</b>'%(_("Type"), advisory[0]['type'], _("Severity"), advisory[0]['severity'])
                        if len(advisory[0]['message'])>0:
                            s+= "<br>%s"%(escape(advisory[0]['message']).replace("\n", "<br>"))
                    else :
                        s+= missing
                    s += "<br>"

            if pkg.repository:
                s += "<br>"
                s += '<b> %s: %s</b>'%(_("Repository"), pkg.repository)
                s += "<br>"

            if pkg.URL:
                s += "<br>"
                s += '<b><a href="%s">%s</a></b>'%(pkg.URL, pkg.URL)
                s += "<br>"

            t = 'requirements'
            s += "<br>"
            s += '<b>%s</b>'%self._formatLink(self.infoshown[t]['title'], t)
            s += "<br>"
            if self.infoshown[t]["show"]:
                if pkg.requirements :
                    s+= "<br>".join(pkg.requirements)
                else:
                    s+= missing
                s += "<br>"

            t = 'files'
            s += "<br>"
            s += '<b>%s</b>'%self._formatLink(self.infoshown[t]['title'], t)
            s += "<br>"
            if self.infoshown[t]["show"]:
                if pkg.filelist :
                    s+= "<br>".join(pkg.filelist)
                else:
                    s+= missing
                s += "<br>"

            t = 'changelog'
            s += "<br>"
            s += '<b>%s</b>'%self._formatLink(self.infoshown[t]['title'], t)
            s += "<br>"
            if self.infoshown[t]["show"]:
                if pkg.changelog:
                    for c in pkg.changelog:
                      s1 = ("<br>%s - %s<br>%s"%(datetime.datetime.fromtimestamp(c[0]), c[1], c[2])).replace("\n", "<br>")
                      s+= s1
                else:
                    s+= missing
                s += "<br>"
            self.info.setValue(s)
        else:
          logger.warning("_setInfoOnWidget without package")

    def _showErrorAndContinue(self, title, error):
      '''
      Shows an error dialog box and continue to work, it supposes error is not critical
      (i.e. a wrong search for instance)
      '''
      self._search_refresh_pending = False
      common.warningMsgBox({'title' : title, "size": (400, 200), "text": error, "richtext":True})
      self._enableAction(True)

    def _showSearchResult(self, packages, createTreeItem=False):
      '''
      Shows search result package list on package view
      if createTreeItem is True clears the table and rebuilds item list
      '''
      sel_pkg = self._selectedPackage()

      #clean up tree
      if createTreeItem:
          self._set_tree_visible(False)

      self.itemList = {}
      # {
      #   name-epoch_version-release.arch : { pkg: dnf-pkg, item: YItem}
      # }

      # Package API doc: http://dnf.readthedocs.org/en/latest/api_package.html
      for pkg in packages:
        item = self._createCBItem(self.packageQueue.checked(pkg),
                                        pkg.name,
                                        pkg.summary,
                                        pkg.version,
                                        pkg.release,
                                        pkg.arch,
                                        pkg.sizeM)
        pkg_name = pkg.fullname
        if sel_pkg :
            if sel_pkg.fullname == pkg_name :
                item.setSelected(True)
        self.itemList[pkg_name] = {
            'pkg' : pkg, 'item' : item
            }
        if not self.update_only:
            item.addCell(" ")
            self._setStatusToItem(pkg,item)

      keylist = sorted(self.itemList.keys())
      v = []
      for key in keylist :
          item = self.itemList[key]['item']
          v.append(item)

      itemCollection = v

      #self.packageList.startMultipleChanges()
      # cleanup old changed items since we are removing all of them
      #self.packageList.setChangedItem(None)
      self.packageList.deleteAllItems()
      self.packageList.addItems(itemCollection)
      #self.packageList.doneMultipleChanges()

      if createTreeItem:
          pass  # tree is hidden during searches; no tree item needed

      self._search_refresh_pending = False
      logger.debug("Search results refreshed with %d packages", len(packages))
      self._updateSearchState()
      self._enableAction(True)


    def _get_available_repos(self):
        """Return sorted list of {'id':…,'name':…} for all enabled repos.

        The result is cached in self._available_repos after the first call so
        subsequent SearchDialog openings are instant.
        """
        if self._available_repos is None:
            try:
                repos = self.backend.GetRepositories(enable_disable='enabled', sync=True)
                repos = [r for r in repos
                         if not r['id'].endswith('-source')
                         and not r['id'].endswith('-debuginfo')]
                repos = sorted(repos, key=lambda r: (r.get('name', ''), r['id']))
                self._available_repos = [{'id': r['id'], 'name': r.get('name', r['id'])} for r in repos]
            except Exception:
                logger.exception("Could not fetch repository list for search dialog")
                self._available_repos = []
        return self._available_repos

    def _get_available_arches(self):
        """Return sorted list of architecture strings found in the package cache.

        Collected by scanning the already-cached packages so no extra backend call
        is needed. The result is cached in self._available_arches.
        """
        if self._available_arches is None:
            try:
                pkgs = self.backend.get_packages('all')
                self._available_arches = sorted({p.arch for p in pkgs if p.arch})
            except Exception:
                logger.exception("Could not collect architecture list for search dialog")
                self._available_arches = []
        return self._available_arches

    def _searchPackages(self):
        '''
        Uses stored search-field flags, _search_text and _search_use_regexp
        to perform a package search and fill the package list widget.

        Returns False if no search is active (empty text and no what-query).
        '''
        search_string = self._search_text
        use_regexp    = self._search_use_regexp

        # --- Dependency / what-search path ---
        if self._search_what_type and self._search_what_value:
            # Resolve scope same as text-search path.
            if self._search_scope:
                filter = self._search_scope
            else:
                _filter_to_scope = {
                    'installed'     : 'installed',
                    'not_installed' : 'available',
                    'to_update'     : 'upgrades',
                    'GUI'           : 'all',
                    'all'           : 'all',
                    'skip_other'    : 'all',
                }
                filter = _filter_to_scope.get(self._filterNameSelected(), 'all')

            caps = [c.strip() for c in self._search_what_value.split(',') if c.strip()]
            options = {
                'scope': filter,
                self._search_what_type: caps,
            }
            if self.newest_only:
                options['latest-limit'] = 1
            if self._search_repos:
                options['repo'] = self._search_repos
            if self._search_arches:
                options['arch'] = self._search_arches
            self._set_tree_visible(False)
            self.backend.Search(options)
            self._enableAction(False)
            return True

        # --- Text / pattern search path ---
        if not search_string:
          return False

        # Resolve scope: if the user explicitly chose one in SearchDialog, use it
        # directly (it is already a valid dnf5daemon scope string).
        # Otherwise map the main filter_box selection to the equivalent scope value.
        if self._search_scope:
            filter = self._search_scope
        else:
            _filter_to_scope = {
                'installed'     : 'installed',
                'not_installed' : 'available',
                'to_update'     : 'upgrades',
                'GUI'           : 'all',
                'all'           : 'all',
                'skip_other'    : 'all',
            }
            filter = _filter_to_scope.get(self._filterNameSelected(), 'all')
        if use_regexp:
          # Regexp mode: single-field search via backend.search().
          # Field priority: summary (if checked) > names (fullname).
          regexp_field = 'summary' if self._search_summary else 'fullname'
          try:
            re.compile(search_string)
          except re.error as exc:
            logger.error("Invalid regular expression '%s': %s", search_string, exc)
            common.warningMsgBox({
              'title': _("Invalid regular expression"),
              'size': (400, 200),
              'text': str(exc),
              'richtext': False,
            })
            # Clear the search text so the loop cannot re-trigger itself.
            self._search_text = ''
            self._search_use_regexp = False
            return False
          self.backend.search(filter, regexp_field, search_string)
        else:
          strings = [s for s in re.split('[ ,|:;]', search_string) if s]
          if self.fuzzy_search:
            strings = [s.join(["*", "*"]) for s in strings]

          options = {
            "scope":          filter,
            "with_nevra":     self._search_nevra,
            "with_provides":  self._search_provides,
            "with_filenames": self._search_filenames,
            "with_binaries":  self._search_binaries,
            "patterns":       strings
          }

          if self._search_src:
            options['with_src'] = True

          if self.newest_only:
            options['latest-limit'] = 1

          if self._search_repos:
            options['repo'] = self._search_repos

          if self._search_arches:
            options['arch'] = self._search_arches

          if not self._search_icase:
            options['icase'] = False

          self.backend.Search(options)

        self._enableAction(False)
        return True

    def _populate_transaction(self) :
        '''
          Populate a transaction
        '''
        if self.packageActionValue == const.Actions.NORMAL:
            for action in const.QUEUE_PACKAGE_TYPES.keys():
                pkg_ids = self.packageQueue.get(action)
                if len(pkg_ids) >0:
                    pkgs = [dnfdragora.misc.pkg_id_to_full_nevra(pkg_id) for pkg_id in pkg_ids]
                    logger.debug('adding: %s %s' %(const.QUEUE_PACKAGE_TYPES[action], pkgs))
                    if action == 'i':
                        self.backend.Install(pkgs, sync=True)
                    elif action == 'u':
                      if self.force_dist_sync:
                        # Force upgrade requests through DistroSync before resolve/do_transaction.
                        distsync_specs = [dnfdragora.misc.to_pkg_tuple(pkg_id)[0] for pkg_id in pkg_ids]
                        logger.debug('Force DistroSync for upgrades: %s', distsync_specs)
                        self.backend.DistroSync(distsync_specs, sync=True)
                      else:
                        self.backend.Update(pkgs, sync=True)
                    elif action == 'r':
                        self.backend.Remove(pkgs, sync=True)
                    else:
                        logger.error('Action %s not managed' % (action))
        elif self.packageActionValue == const.Actions.REINSTALL:
            pkg_ids = self.packageQueue.get('r')
            if len(pkg_ids) >0:
                pkgs = [dnfdragora.misc.pkg_id_to_full_nevra(pkg_id) for pkg_id in pkg_ids]
                logger.debug('Reinstalling %s' %(pkgs))
                self.backend.Reinstall(pkgs, sync=True)
        elif self.packageActionValue == const.Actions.DOWNGRADE:
            pkg_ids = self.packageQueue.get('i')
            if len(pkg_ids) >0:
                pkgs = [dnfdragora.misc.pkg_id_to_full_nevra(pkg_id) for pkg_id in pkg_ids]
                logger.debug('Downgrading %s' %(pkgs))
                self.backend.Downgrade(pkgs, sync=True)
        elif self.packageActionValue == const.Actions.DISTRO_SYNC:
            pkg_ids = self.packageQueue.get('r')
            pkgs=[]
            if len(pkg_ids) >0:
                pkgs.extend([ dnfdragora.misc.to_pkg_tuple(pkg_id)[0] for pkg_id in pkg_ids])
            pkg_ids = self.packageQueue.get('u')
            if len(pkg_ids) >0:
                pkgs.extend([dnfdragora.misc.to_pkg_tuple(pkg_id)[0] for pkg_id in pkg_ids])
            logger.debug('Distro Sync %s' %(pkgs))
            self.backend.DistroSync(pkgs, sync=True)

    def _buildTransaction(self):
      """Build a transaction using the current dependency-resolution options."""
      options = {}
      if self.allow_erasing:
        options['allow_erasing'] = True
        logger.debug('Allow erasing option enabled')
      self.backend.BuildTransaction(options=options)

    def _save_main_window_size(self):
        """Collect and validate the current main window size."""
        try:
            saved_size = {
                'width': self.dialog.width(),
                'height': self.dialog.height(),
            }
            safe_size = self._validate_main_window_size(
                saved_size, self._available_screen_size())
            if safe_size is None:
                logger.warning(
                    "Not saving invalid main window size: %r", saved_size)
                return
            view = self.config.userPreferences.setdefault('view', {})
            if not isinstance(view, dict):
                view = {}
                self.config.userPreferences['view'] = view
            view['main_window_size'] = {
                'width': safe_size[0],
                'height': safe_size[1],
            }
        except Exception:
            logger.exception("Could not save the main window size")

    def saveUserPreference(self, save_window_size=False):
        '''
        Save user preferences and, on exit, the main-window size if enabled.
        The view-state update (filter/view widgets) is guarded with try/except
        so that failures in popup-dialog context (widget not accessible) do not
        prevent the actual YAML file write.
        '''
        try:
            filter = self._filterNameSelected()
            view = self._viewNameSelected()
            saved_view = self.config.userPreferences.get('view')
            if not isinstance(saved_view, dict):
                saved_view = {}
                self.config.userPreferences['view'] = saved_view
            saved_view.update({
                'show': view,
                'filter': filter,
                })

            search = {
                'fuzzy_search': self.fuzzy_search,
                'newest_only': self.newest_only
              }

            if 'settings' in self.config.userPreferences.keys() :
                settings = self.config.userPreferences['settings']
                settings['search'] = search
                if 'show updates at startup' in settings.keys() :
                    if settings['show updates at startup'] :
                        saved_view['filter'] = 'to_update'
                if 'do not show groups at startup' in settings.keys():
                    if settings['do not show groups at startup'] :
                        saved_view['show'] = 'all'
        except Exception:
            logger.exception("saveUserPreference: could not collect view/search state; settings will still be saved")
        if (save_window_size and
                self._is_save_main_window_size_enabled()):
            self._save_main_window_size()
        self.config.saveUserPreferences()

    def _updateActionView(self, newAction):
        '''
            Prepare the dnfdragora view according to the selected new action.
            Remove any selections if the  action is changed (easy way to manage new action)
            Force to rebuild the view if action is changed (easy way to manage new action)
            Args:
                newAction: action to be peroform on selected packages
            Returns:
                if packages view needs to be rebuilt
        '''
        rebuild_package_list = False
        if newAction != self.packageActionValue:
            rebuild_package_list = True
            self.packageActionValue = newAction
            ordered_filters = None
            # reset any old selection to simplfy
            self.packageQueue.clear()
            #1. Changing Filters
            filter_item = 'installed' #default
            enable_select_all = False
            apply_button_text = _("&Apply")
            enable_apply_button = False
            if newAction == const.Actions.NORMAL:
                disable_select_all = True
                #let's get back the last saved filter for NORMAL actions
                filter_item = self.config.userPreferences['view']['filter']
                ordered_filters = [ 'all', 'installed', 'to_update', 'not_installed', 'GUI' ]
                if platform.machine() == "x86_64" :
                    ordered_filters.append('skip_other')
                self.filter_box.setEnabled(not self.update_only)
            elif newAction == const.Actions.DOWNGRADE:
                ordered_filters = [ 'not_installed' ]
                filter_item = 'not_installed'
                apply_button_text = _("&Downgrade")
            elif newAction == const.Actions.REINSTALL:
                ordered_filters = [ 'installed' ]
                apply_button_text = _("&Reinstall")
            elif newAction == const.Actions.DISTRO_SYNC:
                ordered_filters = [ 'installed', 'to_update' ]
                apply_button_text = _("&Distro Sync")
                #distro sync can ber run without any file selected (sync all)
                enable_apply_button = True
                if self.update_only:
                    filter_item = 'to_update'

            for f in self.filters:
                self.filters[f]['item'] = None

            itemColl = []
            for f in ordered_filters:
                item = MUI.YItem(self.filters[f]['title'])
                if filter_item == f:
                    item.setSelected(True)
                # adding item to filters to find the item selected
                self.filters[f]['item'] = item
                itemColl.append(item)

            #self.filter_box.startMultipleChanges()
            self.filter_box.deleteAllItems()
            self.filter_box.addItems(itemColl)
            #self.filter_box.setEnabled(not self.update_only)
            #self.filter_box.doneMultipleChanges()

            # fixing groups
            view = self._viewNameSelected()
            filter = self._filterNameSelected()
            self._fillGroupTree()

            #Change Apply Button text accordingly
            self.applyButton.setLabel(apply_button_text)
            self.applyButton.setEnabled(enable_apply_button)
            #disable "select all" to avoid mistakes
            self.checkAllUpdateButton.setEnabled(enable_select_all)


        return rebuild_package_list

    def _window_closed(self, dialog):
      """Return True if the given dialog window was closed without a CancelEvent.

      Fallback for python-manatools releases up to 0.99.3. There the AUI
      dialogs keep a single pending event that waitForEvent() resets on entry,
      so a window-manager close ('X') delivered while this loop is busy outside
      waitForEvent() (typically during the initial package caching, when the
      polling timeout is very short) closes the window but never reaches
      handleevent(). The loop would then keep running with no window, and
      dnfdragora-updater would consider dnfdragora still running forever.
      Later python-manatools deliver the CancelEvent on the next
      waitForEvent(), and this check never triggers; it can be removed once
      such a release is required.

      Only the Qt backend is covered: the test relies on the isVisible() of
      the backend widget, read through the private _backend_widget because
      isOpen() stays True after the close on the affected releases. The GTK
      backend of those releases rebuilds the closed window instead, which
      cannot be detected from here.
      """
      try:
        widget = getattr(dialog, '_backend_widget', None)
        is_visible = getattr(widget, 'isVisible', None)
        # Only Qt top-level widgets expose isVisible(); other backends are skipped.
        return callable(is_visible) and not is_visible()
      except Exception:
        return False

    def _event_loop_timeout(self):
      """Return the polling timeout used by the main AUI event loop."""
      if self._status in (
        DNFDragoraStatus.CACHING_AVAILABLE,
        DNFDragoraStatus.CACHING_UPDATE,
        DNFDragoraStatus.CACHING_INSTALLED,
      ):
        return 20
      return 200

    def _load_plugins(self):
      """
      Load available plugins from the system.

      Discovers and loads plugins using the PluginLoader. Errors during
      plugin loading are caught and logged to prevent application crash.
      """
      try:
        logger.debug("Loading plugins...")
        self._plugins = self._plugin_loader.discover_plugins()
        logger.info(f"Loaded {len(self._plugins)} plugins")
      except Exception as e:
        logger.error(f"Error loading plugins: {e}", exc_info=True)
        self._plugins = []

    def _run_plugin_dialog(self, plugin):
      """
      Instantiate and run a plugin's dialog.

      Args:
          plugin: The Plugin object to run

      Returns:
          True if the dialog ran successfully, False otherwise
      """
      try:
        dialog_class = self._plugin_loader.get_plugin_dialog_class(plugin)
        if not dialog_class:
          logger.error(f"Failed to get dialog class for plugin {plugin.name}")
          common.errorMsgBox({
              'title': _("Plugin Error"),
              'text': _("Failed to load plugin {0}").format(plugin.name),
              'richtext': True
          })
          return False

        logger.debug(f"Instantiating dialog for plugin {plugin.name}")
        dialog = dialog_class()

        # Disable main dialog while plugin dialog runs
        try:
          self.dialog.setEnabled(False)
        except Exception:
          pass

        try:
          if hasattr(dialog, 'run'):
            dialog.run()
          else:
            logger.error(
                f"Plugin {plugin.name} dialog does not have run() method"
            )
            common.errorMsgBox({
                'title': _("Plugin Error"),
                'text': _("Plugin {0} dialog missing run() method").format(
                    plugin.name
                ),
                'richtext': True
            })
            return False
        finally:
          # Restore main dialog
          try:
            self.dialog.setEnabled(True)
          except Exception:
            pass

        logger.info(f"Successfully ran plugin {plugin.name}")
        return True

      except Exception as e:
        logger.error(f"Error running plugin {plugin.name}: {e}", exc_info=True)
        common.errorMsgBox({
            'title': _("Plugin Error"),
            'text': _("Error running plugin {0}: {1}").format(
                plugin.name, str(e)
            ),
            'richtext': True
        })
        return False

    def _handle_menu_event(self, event):
      """Handle AUI menu events and return (rebuild_package_list, request_exit)."""
      rebuild_package_list = False
      request_exit = False

      item = event.item()
      if item:
        if item == self.fileMenu['reset_sel']:
          self.packageQueue.clear()
          rebuild_package_list = self._rebuildPackageListWithSearchGroup()
        elif item == self.fileMenu['reload']:
          self.backend.CleanCache()
        elif item == self.fileMenu['repos']:
          try:
            self.dialog.setEnabled(False)
          except Exception:
            pass
          rd = dialogs.RepoDialog(self)
          rd.run()
          try:
            self.dialog.setEnabled(True)
          except Exception:
            pass
        elif item == self.fileMenu['quit']:
          request_exit = True
        elif item == self.optionsMenu['user_prefs']:
          up = dialogs.OptionDialog(self)
          up.run()
        elif item == self.ActionMenu['actions']:
          actDlg = dialogs.PackageActionDialog(self, self.packageActionValue)
          newAction = actDlg.run()
          rebuild_package_list = self._updateActionView(newAction)
        elif item == self.ActionMenu.get('update_all') or (
             hasattr(self, 'actionMenu') and item == self.actionMenu.get('update_all')):
          # Update All: select all updates + apply transaction
          if self._selectAllUpdates():
              rebuild_package_list = True
              # Apply immediately after selecting all updates
              self._applyTransaction()
        elif item == self.ActionMenu['history'] or (
             hasattr(self, 'actionMenu') and item == self.actionMenu.get('history')):
          try:
              self.dialog.setEnabled(False)
          except Exception:
              pass
          hd = dialogs.HistoryDialog(self)
          hd.run()
          try:
              self.dialog.setEnabled(True)
          except Exception:
              pass
        elif item == self.ActionMenu.get('advisory_information'):
          try:
            self.dialog.setEnabled(False)
          except Exception:
            pass
          advdlg = dialogs.AdvisoryDialog(self)
          advdlg.run()
          try:
            self.dialog.setEnabled(True)
          except Exception:
            pass
        elif item == self.ActionMenu.get('system_upgrade'):
          self._run_system_upgrade_from_menu()
        elif item == self.ActionMenu.get('offline_transactions'):
          try:
            self.dialog.setEnabled(False)
          except Exception:
            pass
          offdlg = dialogs.OfflineTransactionsDialog(self)
          offdlg.run()
          try:
            self.dialog.setEnabled(True)
          except Exception:
            pass
        elif item == self.helpMenu['help']:
          info = helpinfo.DNFDragoraHelpInfo()
          hd = helpdialog.HelpDialog(info)
          hd.run()
        elif item == self.helpMenu['about']:
          common.AboutDialog(dialog_mode=common.AboutDialogMode.TABBED, size=(320, 240))
        elif item in self._plugin_menu_items:
          plugin = self._plugin_menu_items[item]
          self._run_plugin_dialog(plugin)
      else:
        # AUI menu events expose id() directly on the event for rich text links.
        url = getattr(event, 'id', lambda: None)()
        if url:
          logger.debug("Url selected: %s", url)
          if url in self.infoshown.keys():
            self.infoshown[url]["show"] = not self.infoshown[url]["show"]
            logger.debug("Info to show: %s", self.infoshown)
            sel_pkg = self._selectedPackage()
            self._setInfoOnWidget(sel_pkg)
            self._selPkg = sel_pkg
          else:
            logger.debug("run browser, URL: %s", url)
            webbrowser.open(url, 2)

      return rebuild_package_list, request_exit

    def _handle_widget_event(self, event):
      """Handle AUI widget events and return (rebuild_package_list, request_exit)."""
      rebuild_package_list = False
      request_exit = False
      widget = event.widget()

      if widget == self.quitButton:
        request_exit = True
      elif widget == self.packageList:
        if event.reason() == MUI.YEventReason.ValueChanged:
          if self._search_refresh_pending:
            logger.debug("Ignoring package toggle while search refresh is pending")
            return rebuild_package_list, request_exit
          changedItem = self.packageList.changedItem()
          if changedItem:
            for it in self.itemList:
              if self.itemList[it]['item'] == changedItem:
                pkg = self.itemList[it]['pkg']
                if pkg.installed and self.backend.protected(pkg):
                  common.warningMsgBox({'title': _("Protected package selected"), "size": (400, 200), "text": _("Package %s cannot be removed") % pkg.name, "richtext": True})
                  rebuild_package_list = self._rebuildPackageListWithSearchGroup()
                else:
                  # Checkbox is first column (0).
                  if changedItem.cell(0).checked():
                    if not self.packageQueue.checked(pkg):
                      self.packageQueue.add(pkg, 'u' if pkg.action == 'u' else 'i')
                  elif self.packageQueue.checked(pkg):
                    self.packageQueue.add(pkg, 'r')
                  self._setStatusToItem(pkg, self.itemList[it]['item'], True)
                break
        else:
          logger.debug("Package list selected, but no items changed")
      elif widget == self.reset_search_button:
        self._search_text       = ''
        self._search_nevra      = True
        self._search_provides   = False
        self._search_filenames  = False
        self._search_binaries   = False
        self._search_src        = False
        self._search_summary    = False
        self._search_use_regexp = False
        self._search_repos      = []
        self._search_arches     = []
        self._search_icase      = True
        self._search_scope      = None
        self._search_what_type  = None
        self._search_what_value = ''
        self._search_refresh_pending = False
        rebuild_package_list = True
        self._fillGroupTree()
        self._updateSearchState()
      elif widget == self.find_button:
        # Disable the main dialog while SearchDialog is running to prevent
        # the user from queuing widget events in the background.
        try:
            self.dialog.setEnabled(False)
        except Exception:
            pass
        dlg = None
        try:
          dlg = dialogs.SearchDialog(self)
          dlg.run()
        except Exception:
          logger.exception("Search dialog failed")
        finally:
          # Always restore the main window sensitivity, even when the popup
          # aborts due to backend/ESC edge-cases.
          self.dialog.setEnabled(True)

        if dlg is None:
          return rebuild_package_list, request_exit
        if dlg.action == 'search':
          self._search_nevra      = dlg.search_nevra
          self._search_provides   = dlg.search_provides
          self._search_filenames  = dlg.search_filenames
          self._search_binaries   = dlg.search_binaries
          self._search_src        = dlg.search_src
          self._search_summary    = dlg.search_summary
          self._search_text       = dlg.search_text
          self._search_use_regexp = dlg.search_use_regexp
          self._search_repos      = dlg.search_repos
          self._search_arches     = dlg.search_arches
          self._search_icase      = dlg.search_icase
          self.newest_only        = dlg.search_newest_only
          self.fuzzy_search       = dlg.search_fuzzy
          self._search_scope      = dlg.search_scope
          self._search_what_type  = dlg.search_what_type
          self._search_what_value = dlg.search_what_value
          # Sync the main filter_box to reflect the scope chosen in the search dialog.
          self._selectFilterItem(self._search_scope)
          # Persist search preferences immediately so they survive a crash.
          try:
              self.saveUserPreference()
          except Exception:
              pass
          self._updateSearchState()
          if not self._searchPackages():
            rebuild_package_list = True
            self._fillGroupTree()
        elif dlg.action == 'clear':
          self._search_nevra      = True
          self._search_provides   = False
          self._search_filenames  = False
          self._search_binaries   = False
          self._search_src        = False
          self._search_summary    = False
          self._search_text       = ''
          self._search_use_regexp = False
          self._search_repos      = []
          self._search_arches     = []
          self._search_icase      = True
          self._search_scope      = None
          self._search_what_type  = None
          self._search_what_value = ''
          self._search_refresh_pending = False
          rebuild_package_list = True
          self._fillGroupTree()
          self._updateSearchState()
      elif widget == self.checkAllUpdateButton:
        # Select ALL upgradable packages using helper method
        if self._selectAllUpdates():
            rebuild_package_list = True
      elif widget == self.applyButton:
        # Apply transaction using helper method
        self._applyTransaction()
      elif widget == self.view_box:
        filter = self._filterNameSelected()
        self.checkAllUpdateButton.setEnabled(filter == 'to_update')
        rebuild_package_list = True
        self._search_text  = ''
        self._search_scope = None
        self._search_what_type  = None
        self._search_what_value = ''
        self._fillGroupTree()
        self._updateSearchState()
      elif widget == self.tree:
        rebuild_package_list = True
        self._search_text        = ''
        self._search_what_type   = None
        self._search_what_value  = ''
        self._updateSearchState()
      elif widget == self.filter_box:
        filter = self._filterNameSelected()
        self._fillGroupTree()
        self.checkAllUpdateButton.setEnabled(filter == 'to_update')
        rebuild_package_list = not self._searchPackages()
      else:
        logger.warning("Unmanaged widget event received")

      return rebuild_package_list, request_exit

    def _refresh_ui_after_event(self, rebuild_package_list):
      """Refresh package list and info panel after a single event is processed."""
      if rebuild_package_list:
        filter = self._filterNameSelected()
        search_string = self._search_text
        if not search_string:
          view = self._viewNameSelected()
          if view == 'all':
            # Tree is hidden when view is 'all'; show all packages directly.
            self._fillPackageList(None, filter)
          else:
            sel = self.tree.selectedItem()
            if sel:
              group = self._groupNameFromItem(self.groupList, sel)
              self._fillPackageList(group, filter)

      # Avoid sync GetAttribute calls while transaction is running.
      # The daemon can legitimately be busy and not answer metadata requests quickly.
      if self._status == DNFDragoraStatus.RUN_TRANSACTION:
        return

      sel_pkg = self._selectedPackage()
      if sel_pkg:
        if self._selPkg != sel_pkg:
          self._setInfoOnWidget(sel_pkg)
          self._selPkg = sel_pkg
      else:
        self.info.setValue("")

    def _selectAllUpdates(self):
      """Select ALL upgradable packages from backend, regardless of current view.
      
      Returns:
        bool: True if any packages were selected, False otherwise.
      """
      MUI.YUI.app().busyCursor()
      try:
          updates = self.backend.get_packages('updates')
          if updates:
              for pkg in updates:
                  self.packageQueue.add(pkg, 'u' if pkg.action == 'u' else 'i')
              return True
          return False
      except Exception as e:
          self.exception_handler(e)
          return False
      finally:
          MUI.YUI.app().normalCursor()

    def _applyTransaction(self):
      """Prepare and build transaction from current package queue."""
      # Disable actions while creating and running transaction.
      self._enableAction(False)
      self.pbar_layout.setEnabled(True)
      self._populate_transaction()
      self._buildTransaction()

    def _run_system_upgrade_from_menu(self):
      """Run the system-upgrade workflow from the Actions menu."""
      if not self.systemd_running:
        common.warningMsgBox({
          'title': _('System upgrade'),
          'size': (420, 220),
          'text': _('System upgrade requires systemd because execution is scheduled offline for reboot.'),
          'richtext': True,
        })
        return

      try:
        self.dialog.setEnabled(False)
      except Exception:
        pass
      dlg = dialogs.SystemUpgradeDialog(self)
      result = dlg.run()
      try:
        self.dialog.setEnabled(True)
      except Exception:
        pass

      if not result:
        return

      confirm = common.askYesOrNo({
        'title': _('System upgrade confirmation'),
        'text': _('Are you sure you want to continue with system upgrade to releasever "%s"?') % result['releasever'],
        'default_button': 2,
        'richtext': True,
        'size': (460, 220),
      })
      if not confirm:
        return

      self._run_system_upgrade(result['releasever'])

    def _run_system_upgrade(self, releasever):
      """Prepare and start offline system upgrade transaction."""
      self._enableAction(False)
      self.pbar_layout.setEnabled(True)
      MUI.YUI.app().busyCursor()
      try:
        logger.info("Starting system upgrade workflow for releasever=%s", releasever)
        self.infobar.info(_('Preparing system upgrade session'))

        # 1-2) Close current session and open a new one with target releasever.
        self.backend.ReopenSession({'releasever': releasever})
        self.backend.clear_cache(also_groups=True)

        # 3) Prepare system-upgrade transaction on daemon side.
        self.infobar.info(_('Creating system upgrade transaction'))
        self.backend.SystemUpgrade({'mode': 'distrosync', 'interactive': True}, sync=True)

        # 4) Resolve automatically with allow_erasing=True.
        resolve_result, resolve_items = self.backend.BuildTransaction({'allow_erasing': True}, sync=True)
        if resolve_result != 0:
          errors = self.backend.TransactionProblems(sync=True)
          err = ''.join(errors) if isinstance(errors, list) else str(errors)
          logger.warning("System upgrade resolve failed result=%s errors=%s", resolve_result, err)
          common.warningMsgBox({
            'title': _('System upgrade error'),
            'size': (520, 260),
            'text': _('System upgrade resolve failed:<br>%s') % err.replace('\n', '<br>'),
            'richtext': True,
          })
          # Return to a normal session after failure.
          try:
            self.backend.ReopenSession({})
            self.backend.clear_cache(also_groups=True)
            self._status = DNFDragoraStatus.STARTUP
          except Exception:
            logger.exception("Failed to restore default session after system-upgrade resolve failure")
          self._enableAction(False)
          return

        # 5) Run transaction offline and set reboot as finish action.
        self.packageQueue.clear()
        self._offline_finish_action_pending = 'reboot'
        self._offline_finish_action_retries = 0
        self._offline_transaction_running = True
        self._offline_transaction_prepared = False
        self.infobar.info(_('Scheduling offline system upgrade'))
        self._show_trans_dialog()
        self.backend.RunTransaction({'offline': True})
        self._status = DNFDragoraStatus.RUN_TRANSACTION
      except Exception as err:
        logger.exception("System upgrade workflow failed for releasever=%s: %s", releasever, err)
        common.warningMsgBox({
          'title': _('System upgrade error'),
          'size': (520, 260),
          'text': _('System upgrade failed: %s') % str(err),
          'richtext': True,
        })
        try:
          self.backend.ReopenSession({})
          self.backend.clear_cache(also_groups=True)
        except Exception:
          logger.exception("Failed to restore default session after system-upgrade exception")
        self._status = DNFDragoraStatus.STARTUP
        self._enableAction(False)
      finally:
        MUI.YUI.app().normalCursor()

    def _sync_apply_button_state(self):
      """Keep Apply button enabled state consistent with queue and action mode."""
      if self.packageActionValue != const.Actions.DISTRO_SYNC:
        if self.packageQueue.total() > 0 and not self.applyButton.isEnabled():
          self.applyButton.setEnabled()
        elif self.packageQueue.total() == 0 and self.applyButton.isEnabled():
          self.applyButton.setEnabled(False)
      elif not self.applyButton.isEnabled():
        self.applyButton.setEnabled()

    def handleevent(self):
      """Main AUI event loop coordinating frontend and backend asynchronous events."""
      self.running = True
      while self.running:
        _active_dialog = (self._trans_dialog.dialog
                          if self._trans_dialog is not None else self.dialog)
        event = _active_dialog.waitForEvent(self._event_loop_timeout())
        eventType = event.eventType()

        if eventType == MUI.YEventType.TimeoutEvent and self._window_closed(_active_dialog):
          # Handled below as a normal user close of the active dialog.
          if self._trans_dialog is not None:
            logger.warning("Transaction dialog closed without a cancel event")
          else:
            logger.warning("Main window closed without a cancel event, quitting")
          eventType = MUI.YEventType.CancelEvent

        rebuild_package_list = False
        request_exit = False

        if eventType == MUI.YEventType.CancelEvent:
          logger.debug("User triggered cancel event")
          if self._trans_dialog is not None:
            # Respect the dialog close policy: only close when request_close allows it.
            if self._trans_dialog.request_close():
              logger.debug("User closed transaction dialog")
              self._close_trans_dialog()
              # Clean up download and transaction data
              self.__resetDownloads()
              #restore actions to Normal
              self._updateActionView(const.Actions.NORMAL)
              # TODO change UI and manage this better afer a transaction report
              self.backend.clear_cache(also_groups=True)
              self.packageQueue.clear()
              self._invalidate_search_results()
              self._status = DNFDragoraStatus.RESET_SESSION
              self._transaction_noreply_warned = False
              self._enableAction(False)
              # NOTE: do NOT call backend.ResetSession() here.
              # OnTransactionAfterComplete arrives as a D-Bus signal BEFORE the
              # RunTransaction D-Bus method reply, so _sent is still True at this
              # point. ResetSession would be rejected with "Command in progress".
              # The RunTransaction event handler below waits for the reply (which
              # clears _sent) and then issues ResetSession safely.
              rebuild_package_list = True
            else:
              logger.warning("User requested close while transaction is still running")
              request_exit = True
          else:
            request_exit = True
        elif eventType == MUI.YEventType.MenuEvent:
          if self._trans_dialog is None:
            rebuild_package_list, request_exit = self._handle_menu_event(event)
        elif eventType == MUI.YEventType.WidgetEvent:
          if self._trans_dialog is not None:
            if self._trans_dialog.handle_event(event):
              self._close_trans_dialog()
              # Clean up download and transaction data
              self.__resetDownloads()
              #restore actions to Normal
              self._updateActionView(const.Actions.NORMAL)
              # TODO change UI and manage this better afer a transaction report        
              self.backend.clear_cache(also_groups=True)
              self.packageQueue.clear()
              self._invalidate_search_results()
              self._status = DNFDragoraStatus.RESET_SESSION
              self._transaction_noreply_warned = False
              self._enableAction(False)
              # NOTE: do NOT call backend.ResetSession() here.
              # OnTransactionAfterComplete arrives as a D-Bus signal BEFORE the
              # RunTransaction D-Bus method reply, so _sent is still True at this
              # point. ResetSession would be rejected with "Command in progress".
              # The RunTransaction event handler below waits for the reply (which
              # clears _sent) and then issues ResetSession safely.
              rebuild_package_list = True
          else:
            rebuild_package_list, request_exit = self._handle_widget_event(event)
        elif eventType == MUI.YEventType.TimeoutEvent:
          rebuild_package_list = self._manageDnfDaemonEvent()
          if rebuild_package_list:
            logger.debug("Rebuilding %s", rebuild_package_list)
            self._fillGroupTree()
        else:
          logger.warning("Unmanaged event type received: %s", eventType)

        if request_exit:
          self.running = False
          break

        self._refresh_ui_after_event(rebuild_package_list)
        self._sync_apply_button_state()
        if self._status == DNFDragoraStatus.RUNNING and self._caching_filter_pending is None:
          # Keep pointer state sane on platforms where a stale busy cursor can survive
          # asynchronous startup/caching transitions.
          MUI.YUI.app().normalCursor()

      # Save user prefs on exit
      self.saveUserPreference(save_window_size=True)

      if MUI.YUI.app().isTextMode():
        self.glib_loop.quit()

      self.dialog.destroy()

      try:
          self.backend.quit()
      except Exception as err:
        logger.exception("Exception on backend quit: %s", err)
      self.loop_has_finished = True

      self.backend.waitForLastAsyncRequestTermination()

      if MUI.YUI.app().isTextMode():
        self.glib_thread.join()

      #self.backend.quit()
      #self.backend.release_root_backend()

    def _show_trans_dialog(self):
        """Create the transaction progress dialog and hide the main window."""
        self._trans_dialog = progress_ui.TransactionProgressDialog(self)
        self._trans_dialog.open()

    def _close_trans_dialog(self):
        """Destroy the transaction progress dialog and restore the main window."""
        if self._trans_dialog is not None:
            self._trans_dialog.close()
            self._trans_dialog = None
        self._offline_transaction_running = False
        self._offline_transaction_prepared = False
        self.infobar.reset_all()
        self.pbar_layout.setEnabled(True)

    def _OnRepoMetaDataProgress(self, name, frac):
      '''Repository Metadata Download progress.'''
      values = (name, frac)
      #print('on_RepoMetaDataProgress (root): %s', repr(values))
      logger.debug('OnRepoMetaDataProgress: %s', repr(values))
      if frac == 0.0:
        self.infobar.reset_all()
        self.infobar.info_sub(name)
      elif frac == 1.0:
        self.infobar.set_progress(1.0)
      else:
        self.infobar.set_progress(frac)

    def _OnTransactionEvent(self, event, data):
      ''' Manage a transaction event'''
      values = (event, data)
      logger.debug('OnTransactionEvent: %s', repr(values))
      if event == 'OnTransactionActionStart':
        self._transaction_noreply_warned = False
      elif event == 'OnTransactionAfterComplete' or event == 'OnTransactionTimeoutEvent':
        if self._trans_dialog is not None:
          self._trans_dialog.mark_complete(event == 'OnTransactionAfterComplete')
        else:
            logger.warning("Transaction complete event received, but transaction dialog is not open")

    def _handle_run_transaction_abort(self, error):
      '''Handle RunTransaction failure while transaction dialog is active.'''
      err_text = str(error) if error is not None else _('Unknown transaction error')
      logger.error('RunTransaction aborted: %s', err_text)

      self._offline_finish_action_pending = None
      self._offline_finish_action_retries = 0
      self._offline_transaction_running = False
      self._offline_transaction_prepared = False
      self._transaction_noreply_warned = False

      if self._trans_dialog is not None:
        # Keep the log dialog open and let user close it gracefully.
        self._trans_dialog.on_error(_('Transaction aborted: %(err)s') % {'err': err_text})
        self._trans_dialog.mark_complete(False)
        self._status = DNFDragoraStatus.RUN_TRANSACTION
        return

      title = _('Error in status %(status)s on %(event)s') % {
        'status': self._status,
        'event': 'RunTransaction',
      }
      common.warningMsgBox({'title': title, 'size': (400, 200), 'text': err_text, 'richtext': True})
      try:
        self.backend.reloadDaemon()
      except Exception as reload_err:
        logger.error('reloadDaemon failed during transaction-abort recovery: %s', reload_err)
      self.backend.clear_cache(also_groups=True)
      self.packageQueue.clear()
      self._status = DNFDragoraStatus.STARTUP
      self._enableAction(False)

    def _try_finalize_offline_finish_action(self):
      '''
      Apply pending offline finish action when the async RunTransaction command
      has fully released and an offline transaction is confirmed as pending.
      '''
      if self._offline_finish_action_pending is None:
        return

      if self.backend._sent:
        return

      if not hasattr(self.backend, 'OfflineGetStatus') or not hasattr(self.backend, 'OfflineSetFinishAction'):
        logger.error("Offline API missing in backend; cannot set offline finish action")
        common.warningMsgBox({
          'title': _('Offline transaction warning'),
          'size': (400, 200),
          'text': _('Offline transaction was requested, but backend Offline APIs are not available.'),
          'richtext': True,
        })
        self._offline_finish_action_pending = None
        self._offline_finish_action_retries = 0
        return

      try:
        pending, _status = self.backend.OfflineGetStatus(sync=True)
      except Exception as err:
        self._offline_finish_action_retries += 1
        logger.debug("OfflineGetStatus retry %d/%d failed: %s",
                     self._offline_finish_action_retries,
                     self._offline_finish_action_retry_max,
                     err)
        if self._offline_finish_action_retries >= self._offline_finish_action_retry_max:
          logger.exception("Failed to get offline status after retries: %s", err)
          common.warningMsgBox({
            'title': _('Offline transaction warning'),
            'size': (400, 200),
            'text': _('Offline transaction was requested, but status verification failed: %s') % str(err),
            'richtext': True,
          })
          self._offline_finish_action_pending = None
          self._offline_finish_action_retries = 0
        return

      if not pending:
        self._offline_finish_action_retries += 1
        if self._offline_finish_action_retries >= self._offline_finish_action_retry_max:
          logger.warning("Offline transaction not pending after %d retries; skipping finish action",
                         self._offline_finish_action_retry_max)
          common.warningMsgBox({
            'title': _('Offline transaction warning'),
            'size': (400, 200),
            'text': _('Offline transaction was requested, but no pending offline transaction was detected.'),
            'richtext': True,
          })
          self._offline_finish_action_pending = None
          self._offline_finish_action_retries = 0
        return

      try:
        success, error_msg = self.backend.OfflineSetFinishAction(self._offline_finish_action_pending, sync=True)
        if not success:
          logger.warning("Failed to set offline finish action '%s': %s",
                         self._offline_finish_action_pending, error_msg)
          common.warningMsgBox({
            'title': _('Offline transaction warning'),
            'size': (400, 200),
            'text': _('Offline transaction was created, but setting finish action failed: %s') % error_msg,
            'richtext': True,
          })
        else:
          self._offline_transaction_prepared = True
          self._offline_transaction_running = False
          if self._trans_dialog is not None:
            self._trans_dialog.mark_offline_scheduled(self._offline_finish_action_pending)
      except Exception as err:
        logger.exception("Failed to set offline finish action '%s': %s",
                         self._offline_finish_action_pending, err)
        common.warningMsgBox({
          'title': _('Offline transaction warning'),
          'size': (400, 200),
          'text': _('Offline transaction was created, but setting finish action failed: %s') % str(err),
          'richtext': True,
        })
        self._offline_transaction_prepared = True
        self._offline_transaction_running = False
        if self._trans_dialog is not None:
          # Even when set_finish_action fails, offline transaction is typically
          # still scheduled with default reboot behavior.
          self._trans_dialog.mark_offline_scheduled('reboot')
      finally:
        self._offline_finish_action_pending = None
        self._offline_finish_action_retries = 0

    def exception_handler(self, e):
      """Handle frontend exceptions; keep transaction alive on transient DBus NoReply."""
      msg = str(e)
      err, errmsg = self._parse_error(msg)
      if err == 'NoReply' and self._status == DNFDragoraStatus.RUN_TRANSACTION:
        if not self._transaction_noreply_warned:
          logger.warning("Transient DBus NoReply during RUN_TRANSACTION; keeping transaction alive")
          # TODO remove later
          common.warningMsgBox({
            'title': _("Backend busy"),
            'size': (400, 200),
            'text': _("The backend is busy processing the transaction. The operation will continue and progress events will still be tracked."),
            'richtext': False
          })
          self._transaction_noreply_warned = True
        return
      super().exception_handler(e)

    def _OnRPMProgress(self, package, action, te_current, te_total, ts_current, ts_total):
      ''' _OnRPMProgress manages RPM Progress event
          Parameters
            @param package:    package name
            @param action:     constant transaction set state (which ones?)
            @param te_current: current number of bytes processed in the transaction element being processed
            @param te_total:   total number of bytes in the transaction element being processed
            @param ts_current: number of processes completed in whole transaction
            @param ts_total:   total number of processes in the transaction.
      '''
      values = (package, action, te_current, te_total, ts_current, ts_total)
      if (te_current == 0 or te_current == te_total):
        logger.debug('OnRPMProgress: %s', repr(values))

      num = ' ( %i/%i )' % (ts_current, ts_total)
      if ',' in package:  # this is a pkg_id
        name = dnfdragora.misc.pkg_id_to_full_name(package)
      else:  # this is just a pkg name (cleanup)
        name = package

      if (not self._package_name or name != self._package_name or self._action_name != action):
        #let's log once
        logger.debug('OnRPMProgress : [%s]', package)
        self._package_name = name
        self._action_name = action
        try:
          self.infobar.info_sub(const.RPM_ACTIONS[action] % name)
        except KeyError:
          logger.error('OnRPMProgress: unknown action %s', action)
          self.infobar.info_sub(_("Unknown action %(action)s on %(name)s")%({'action':action, 'name':name}))

      if te_current > 0 and te_current <= te_total:
          frac = float(te_current) / float(te_total)
          self.infobar.set_progress(frac, label=num)

    def _OnGPGImport(self, session_object_path, key_id, user_ids, key_fingerprint, key_url, timestamp):
        values = (key_id, user_ids, key_fingerprint, key_url, timestamp)
        self._gpg_confirm = values
        logger.debug('OnGPGImport(%s) - %s', session_object_path, repr(values))
        # get info about gpgkey to be comfirmed
        if values:  # There is a gpgkey to be verified
            logger.debug('GPGKey : %s' % repr(values))
            resp = dialogs.ask_for_gpg_import(values)
            self.backend.ConfirmGPGImport(key_id, resp, sync=True)

    def _OnTransactionVerifyStart(self, session_object_path, total):
      '''
        Transaction verification start.
        Args:
            @session_object_path: object path of the dnf5daemon session
            @total: total to process
      '''
      values = (session_object_path, total)
      logger.debug('OnTransactionVerifyStart: %s', repr(values))
      if session_object_path != self.backend.session_path :
        logger.warning("OnTransactionVerifyStart: Different session path received")
        return
      if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
          self._trans_dialog.on_verify_start(total)
      else:
        self.infobar.set_progress(0.0)
        self.infobar.info(_('Transaction verification'))

    def _OnTransactionVerifyProgress(self, session_object_path, processed, total):
      '''
        Transaction verification in progress.
        Args:
            @session_object_path: object path of the dnf5daemon session
            @processed: amount already processed
            @total: total to process
      '''
      if session_object_path != self.backend.session_path :
          logger.warning("_OnTransactionVerifyProgress: Different session path received")
          return
      total_frac = processed / total if total > 0 else 0
      if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
          self._trans_dialog.on_verify_progress(processed, total)
      else:
        self.infobar.set_progress(total_frac)

    def _OnTransactionVerifyStop(self, session_object_path, total):
      '''
        Transaction verification has finished
        Args:
            @session_object_path: object path of the dnf5daemon session
            @total: total to process
      '''
      values = (session_object_path, total)
      logger.debug('OnTransactionVerifyStop: %s', repr(values))
      if session_object_path != self.backend.session_path :
        logger.warning("OnTransactionVerifyStop: Different session path received")
        return
      if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
          self._trans_dialog.on_verify_stop(total)
      else:
        self.infobar.reset_all()

    def _OnTransactionActionStart(self, session_object_path, nevra, action, total):
        '''
            Processing (installation or removal) of the package has started.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @nevra: full NEVRA of the package
                @action: one of the dnfdaemon::RpmTransactionItem::Actions enum
                @total: total to process
        '''
        #TODO how to get string from action and maybe localized?
        act_str = libdnf5.base.transaction.transaction_item_action_to_string(action)
        values = (session_object_path, nevra, action, act_str, total)
        logger.debug('OnTransactionActionStart: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionActionStart: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_action_start(nevra, act_str)
        else:
            self.infobar.set_progress(0.0)
            self.infobar.info( _('Transaction for package <%(nevra)s> started') %{'nevra': nevra })

    def _OnTransactionActionProgress(self, session_object_path, nevra, processed, total):
        '''
            Progress in processing of the package.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @nevra: full NEVRA of the package
                @processed: amount already processed
                @total: total to process
        '''
        values = (session_object_path, nevra, processed, total)
        logger.debug('OnTransactionActionProgress: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionActionProgress: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_action_progress(nevra, processed, total)
        else:
            self.infobar.info( _('Transaction for package <%(nevra)s> in progress') %{'nevra': nevra, })

    def _OnTransactionActionStop(self, session_object_path, nevra, total):
        '''
            Processing of the item has finished.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @nevra: full NEVRA of the package
                @total: total processed
        '''
        values = (session_object_path, nevra, total)
        logger.debug('OnTransactionActionStop: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionActionStop: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_action_stop(nevra)
        else:
            self.infobar.reset_all()

    def _OnTransactionElemProgress(self, session_object_path, nevra, processed, total):
        """
        Overall progress in transaction item processing. Called right before an item is processed.
        Args:
            @session_object_path: object path of the dnf5daemon session
            @nevra: full NEVRA of the package
            @processed: amount already processed (starting from 0, just before it is processed)
            @total: total to process
        """
        values = (session_object_path, nevra, total)
        logger.debug('OnTransactionElemProgress: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionElemProgress: Different session path received")
            return
        total_frac = (processed+1) / total if total > 0 else 0
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_elem_progress(nevra, processed, total)
        else:
            self.infobar.set_progress(total_frac)
            self.infobar.info( _('Transaction in progress: <%(nevra)s> starts') %{'nevra': nevra, })

    def _OnTransactionTransactionStart(self, session_object_path, total):
        '''
            Preparation of transaction packages has started.
            Manages the transaction_transaction_start signal.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @total: total to process
        '''
        values = (session_object_path, total)
        logger.debug('OnTransactionTransactionStart: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionTransactionStart: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_transaction_start(total)
        else:
            self.infobar.set_progress(0.0)
            self.infobar.info( _('Preparation of transaction'))

    def _OnTransactionTransactionProgress(self, session_object_path, processed, total):
        '''
            Progress in preparation of transaction packages.
            Manages the transaction_transaction_progress signal.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @processed: amount already processed
                @total: total to process
        '''
        values = (session_object_path, processed, total)
        logger.debug('OnTransactionTransactionProgress: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionTransactionProgress: Different session path received")
            return
        total_frac = processed / total if total > 0 else 0
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_transaction_progress(processed, total)
        else:
            self.infobar.set_progress(total_frac)
            self.infobar.info( _('Preparation of transaction'))

    def _OnTransactionTransactionStop(self, session_object_path, total):
        '''
            Preparation of transaction packages has finished.
            Manages thetransaction_transaction_stop signal.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @total: total to process
        '''
        values = (session_object_path, total)
        logger.debug('OnTransactionTransactionStop: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionTransactionStop: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_transaction_stop(total)
        else:
            self.infobar.reset_all()

    def _OnTransactionScriptStart(self, session_object_path, nevra, scriptlet_type):
        '''
            The scriptlet has started.
            Manages the transaction_script_start signal.
            Args:
            @session_object_path: object path of the dnf5daemon session
            @nevra: full NEVRA of the package script belongs to
            @scriptlet_type: scriptlet type that started (pre, post,...)
        '''
        scriptletType=libdnf5.rpm.TransactionCallbacks.script_type_to_string(scriptlet_type)
        values = (session_object_path,nevra, scriptlet_type, scriptletType)
        logger.debug('OnTransactionScriptStart: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionScriptStart: Different session path received")
            return

        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_script_start(nevra, scriptletType)
        else:
            self.infobar.set_progress(0.0)
            self.infobar.info( _('Scriptlet <%(nevra)s> started') %{'nevra': nevra, })

    def _OnTransactionScriptStop(self, session_object_path, nevra, scriptlet_type, return_code):
        '''
            The scriptlet has successfully finished.
            Manages the transaction_script_stop signal.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @nevra: full NEVRA of the package script belongs to
                @scriptlet_type: scriptlet type that started (pre, post,...)
                @return_code: return value of the script
        '''
        scriptletType=libdnf5.rpm.TransactionCallbacks.script_type_to_string(scriptlet_type)
        values = (session_object_path,nevra, scriptlet_type, scriptletType, return_code)
        logger.debug('OnTransactionScriptStop: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("OnTransactionScriptStop: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_script_stop(nevra, scriptletType, return_code)
        else:
            self.infobar.reset_all()

    def _OnTransactionScriptError(self, session_object_path, nevra, scriptlet_type, return_code):
        '''
            The scriptlet has finished with an error.
            Manages the transaction_script_error signal.
            Args:
                @session_object_path: object path of the dnf5daemon session
                @nevra: full NEVRA of the package script belongs to
                @scriptlet_type: scriptlet type that started (pre, post,...)
                @return_code: return value of the script
        '''
        scriptletType=libdnf5.rpm.TransactionCallbacks.script_type_to_string(scriptlet_type)
        values = (session_object_path,nevra, scriptlet_type, scriptletType, return_code)
        logger.error('_OnTransactionScriptError: %s', repr(values))
        if session_object_path != self.backend.session_path :
            logger.warning("_OnTransactionScriptError: Different session path received")
            return
        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_script_error(nevra, scriptletType, return_code)
        else:
            self.infobar.reset_all()

    def __addDownload(self, download_id, description, total_to_download):
      '''
          add new download events
      '''
      downloads = self._download_events['downloads']
      if download_id in downloads.keys():
        logger.warning("ID %s is already present", download_id)
        if description != downloads[download_id]['description']:
          logger.warning("Probably overriding an old value %s with %s",
                         downloads[download_id]['description'], description)
      downloads[download_id] = {
        'description'       : description,
        'downloaded'        : 0,
        'total_to_download' : total_to_download,
      }

    def __resetDownloads(self):
      '''
        reset download evennts either repos or packages
      '''
      if (self._download_events['in_progress'] != 0):
        logger.warning("Resetting download events with %d events still in progress", self._download_events['in_progress'])
        for download in self._download_events['downloads'].values():
          if download['downloaded'] != download['total_to_download']:
            logger.warning("Download of %s not completed", download['description'])
      self._download_events = {
        'in_progress' : 0,
        'downloads'    : {},
      }

    def __getDownloadInfo(self, download_id):
      '''
          get information for a given download
          Args:
            download_id: id of a downloaded object
          Returns a dictionary with the following keys:
            'description'       : the description of the downloaded object
            'downloaded'        : bytes already downloaded
            'total_to_download' : total bytes to download
      '''
      downloads = self._download_events['downloads']
      if download_id not in downloads.keys():
        logger.error("Download id %s is not present", download_id)
        # prevents to return None
        self._download_events['downloads'][download_id] = {
          'description'       : _("Unknown"),
          'downloaded'        : 0,
          'total_to_download' : 0,
        }

      return downloads[download_id]

    def _OnDownloadStart(self, session_object_path, download_id, description, total_to_download):
      '''
         Starting a new parallel download batch managing signal download_add_new
            Args:
                session_object_path: object path of the dnf5daemon session
                download_id: unique id of downloaded object (repo or package)
                description: the description of the downloaded object
                total_to_download: total bytes to download
      '''
      values =  (download_id, description, total_to_download)
      logger.debug('OnDownloadStart(%s) %s', session_object_path, repr(values))

      if session_object_path != self.backend.session_path :
        logger.warning("OnDownloadStart: Different session path received")
        return
      #if self._download_events['in_progress'] == 0:
      # self.infobar.info(_('Downloading'))

      self._download_events['in_progress'] += 1
      self.__addDownload(download_id, description, total_to_download)

      if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
          self._trans_dialog.on_download_start(download_id, description, total_to_download)
      else:
        self.infobar.set_progress(0.0)
        self.infobar.info(_('Start downloading [%(count_files)d] - file %(id)s - %(description)s ...') %
            {'count_files': len(self._download_events['downloads'].keys()), 'id': download_id, 'description':description })

    def _OnDownloadProgress(self, session_object_path, download_id, total_to_download, downloaded):
        '''
            Progress for a single element in the batch. Manage signal download_progress.
            Args:
                session_object_path: object path of the dnf5daemon session
                download_id: unique id of downloaded object (repo or package)
                total_to_download: total bytes to download
                downloaded: bytes already downloaded
        '''
        values =  (download_id, total_to_download, downloaded)
        if session_object_path != self.backend.session_path :
            logger.warning("OnDownloadProgress(%s): Different session path received. %s", session_object_path, repr(values))
            return

        download = self.__getDownloadInfo(download_id)
        if download['total_to_download'] != total_to_download:
            logger.warning("Dimension does not match for object [%s]:[%s]", download_id, download['description'])
        if total_to_download > 0:
            download['total_to_download'] = total_to_download
        download['downloaded'] = downloaded

        # When the event carries an unknown total (-1), fall back to the last
        # positive total stored in the download dict.  This prevents the
        # fraction from jumping back to 0 on alternating events where
        # dnf5daemon oscillates between a real size and -1 for the same id.
        effective_total = total_to_download if total_to_download > 0 else download['total_to_download']
        total_frac = downloaded / effective_total if effective_total > 0 else 0
        logger.debug('OnDownloadProgress: %s frac=%.3f (effective_total=%s)',
                     download_id, total_frac, effective_total)

        if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
            self._trans_dialog.on_download_progress(download_id, downloaded, effective_total)
        else:
          self.infobar.set_progress(total_frac)
          self.infobar.info(_('Downloading file %(id)s - %(description)s in progress')%
                            { 'id': download_id, 'description':download['description'] })

    def _OnDownloadEnd(self, session_object_path, download_id, status, error):
      '''
          Download of af single element ended. Manage signal download_end.
            Args:
                session_object_path: object path of the dnf5daemon session
                download_id: unique id of downloaded object (repo or package)
                status: (0 - successful, 1 - already exists, 2 - error)
                error: error message in case of failed download
      '''
      download = self.__getDownloadInfo(download_id)
      values =  (download_id, download['description'], status, error)
      logger.debug('OnDownloadEnd %s', repr(values))

      # Keep internal download counters consistent also while transaction dialog
      # is active, otherwise reset reports stale in-progress downloads.
      if status in (0, 1):
        if download['total_to_download'] > 0:
          download['downloaded'] = download['total_to_download']
      if self._download_events['in_progress'] > 0:
        self._download_events['in_progress'] -= 1

      if self._trans_dialog is not None and self._status == DNFDragoraStatus.RUN_TRANSACTION:
          self._trans_dialog.on_download_end(download_id, download['description'], status, error)
      else:
        # (0 - successful, 1 - already exists, 2 - error)
        if status == 0 or status == 1:  # download OK or already exists
          logger.debug('Downloaded : %s - %s', download_id, download['description'])
        else:
          logger.error('Download Error : [%s]:[%s] - %s', download_id, download['description'], error)

        self.infobar.info_sub("")
      if self._download_events['in_progress'] == 0:
        if self._trans_dialog is None or self._status != DNFDragoraStatus.RUN_TRANSACTION:
          self.infobar.reset_all()
        self.__resetDownloads()

    def _OnErrorMessage(self, session_object_path, download_id, error, url, metadata):
      logger.error('OnErrorMessage(%s) - name: %s, err: %s url: %s, metadata: %s ', session_object_path, download_id, error, url, metadata)
      label= '( %s - %s)' % (download_id, error)
      self.infobar.set_progress(0.0, label=label)
      # TODO I don't like to add a label that is not deleted, but it is an error we show it right now...

    def _cachingRequest(self, pkg_flt):
      '''
      request for packages to be cached
      @params pkg_flt (available, installed, updates)
      “all”, “installed”, “available”, “upgrades”, “upgradable”
      '''
      # Prevent race conditions: wait for pending request to complete
      if self._caching_filter_pending is not None:
        logger.warning('Caching request for %s ignored: pending request for %s still in progress',
                       pkg_flt, self._caching_filter_pending)
        return

      logger.debug('Start caching %s', pkg_flt)
      filter = pkg_flt
      #TODO manage upgrades/upgradable correctly
      if pkg_flt == "updates":
        filter = "upgrades"

      options = {"package_attrs": [
        #"name",
        #"epoch",
        #"version",
        #"release",
        #"arch",
        "repo_id",
        #"from_repo_id",
        #"is_installed",
        "install_size",
        "download_size",
        #"sourcerpm",
        "summary",
        #"url",
        #"license",
        #"description",
        #"files",
        #"changelogs",
        #"provides",
        #"requires",
        #"requires_pre",
        #"conflicts",
        #"obsoletes",
        #"recommends",
        #"suggests",
        #"enhances",
        #"supplements",
        #"evr",
        "nevra",
        #"full_nevra",
        #"reason",
        #"vendor",
        "group",
        ],
        "scope": filter }
      
      # Mark this filter as pending BEFORE changing status and making the async call
      self._caching_filter_pending = pkg_flt
      
      if pkg_flt == 'updates':
        self.infobar.info_sub(_("Caching updates"))
        self._status = DNFDragoraStatus.CACHING_UPDATE
      elif pkg_flt == 'installed':
        self.infobar.info_sub(_("Caching installed"))
        self._status = DNFDragoraStatus.CACHING_INSTALLED
        #self.backend.reloadDaemon()
      elif pkg_flt == 'available':
        self.infobar.info_sub(_("Caching available"))
        self._status = DNFDragoraStatus.CACHING_AVAILABLE
        #self.backend.reloadDaemon()
      else:
        logger.error("Wrong package filter %s", pkg_flt)
        self._caching_filter_pending = None
        return
      
      logger.info('Requesting GetPackages for filter=%s (pkg_flt=%s), status=%s',
                  filter, pkg_flt, self._status)
      self.backend.GetPackages(options)

    def _populateCache(self, pkg_flt, po_list) :
      # is this type of packages is already cached ?
      if not self.backend.cache.is_populated(pkg_flt):
        pkgs = self.backend.make_pkg_object(po_list, pkg_flt)
        self.backend.cache.populate(pkg_flt, pkgs)

    def _check_MD_cache_expired(self):
      ''' Check metadata expired if enabled or dnf makecache is disabled '''
      # check if MD cache management is disabled
      if self.md_update_interval <= 0:
        logger.debug("Metadata expired check disabled")
        return False
      # check this is the first time dnfdragora is run for this user
      if not self.md_last_refresh_date:
        logger.debug("Never downloaded Metadata before, forcing it now")
        return True

      logger.debug("Last Metadata check was %s", self.md_last_refresh_date)
      time_fmt = '%Y-%m-%d %H:%M'
      now = datetime.datetime.now()
      refresh_period = datetime.timedelta(hours=self.md_update_interval)
      last_refresh = datetime.datetime.strptime(self.md_last_refresh_date, time_fmt)
      period = now - last_refresh
      logger.debug("now: %s, elapsed: %s, download Metadata: %s", now, period, (period > refresh_period))
      return period > refresh_period

    def _set_MD_cache_refreshed(self):
      ''' set  '''
      time_fmt = '%Y-%m-%d %H:%M'
      now = datetime.datetime.now()
      now_str = now.strftime(time_fmt)
      self.config.userPreferences['settings']['metadata']['last_update'] = now_str
      self.md_last_refresh_date =  now_str

    def _start_caching_packages(self):
      ''' Start caching packages from installed
        next ones are requested after automatically.
      '''
      self.infobar.reset_all()
      self.backend.cache.reset()
      # Reset caching tracking
      self._caching_filter_pending = None
      self._caching_sequence = []
      self.infobar.info(_('Creating packages cache'))
      logger.info('Starting caching sequence: installed -> updates -> available')
      self._cachingRequest('installed')

    def _OnBuildTransaction(self, info):
      '''
          manages BuildTransaction event from dnfdaemon "resolve" transaction action.
          Provides:
            @resolve: array of resolve information
            @result: problems detected during transaction resolving. Possible values are
              0 - no problem,
              1 - no problem, but some info / warnings are present
              2 - resolving failed.
      '''

      self.infobar.reset_all()
      if not info['error']:
        result, resolve = info['result']
        if result == 1: #Transaction WARNING
          errors = self.backend.TransactionProblems(sync=True)
          err =  "".join(errors) if isinstance(errors, list) else errors if type(errors) is str else repr(errors);
          common.warningMsgBox({'title'  : _('Transaction with warnings',), 'size': (400, 200), 'text' : err.replace("\n", "<br>"), 'richtext' : True })
          logger.warning("Transaction with warnings: %s", repr(errors))

        ok = result == 0 # Avoid to die "or result == 1" TODO manage Warning
        if ok:
          self.started_transaction = {
            'Install': {},
            'Remove':{},
            'Upgrade': {},
            'Reinstall':{},
            'Downgrade':{},
          }
          for typ, action, who, unk, pkg in resolve:
            '''
              [
                ['Package',
                'Install',
                'User',
                {},
                {'arch': 'x86_64', 'download_size': 2415775, 'epoch': '0', 'evr': '0.9.8083-18.mga9', 'from_repo_id': '', 'id': 5516, 'install_size': 6494742, 'name': 'btanks', 'reason': 'None', 'release': '18.mga9', 'repo_id': 'mageia-x86_64', 'version': '0.9.8083'}
                ],
                ['Package', 'Install', 'Dependency', {}, {'arch': 'noarch', 'download_size': 26482294, 'epoch': '0', 'evr': '0.9.8083-18.mga9', 'from_repo_id': '', 'id': 5517, 'install_size': 30026310, 'name': 'btanks-data', 'reason': 'None', 'release': '18.mga9', 'repo_id': 'mageia-x86_64', 'version': '0.9.8083'}],
                ['Package', 'Install', 'Dependency', {}, {'arch': 'x86_64', 'download_size': 36137, 'epoch': '0', 'evr': '1.2.12-16.mga9', 'from_repo_id': '', 'id': 11240, 'install_size': 65688, 'name': 'lib64SDL_image1.2_0', 'reason': 'None', 'release': '16.mga9', 'repo_id': 'mageia-x86_64', 'version': '1.2.12'}],
                ['Package', 'Upgrade', 'External User', {'replaces': [4176]}, {'arch': 'x86_64', 'download_size': 72815326, 'epoch': '0', 'evr': '115.6.0-1.mga9', 'from_repo_id': '', 'id': 37188, 'install_size': 255879886, 'name': 'thunderbird', 'reason': 'External User', 'release': '1.mga9', 'repo_id': 'updates-x86_64', 'version': '115.6.0'}],
                ['Package', 'Upgrade', 'External User', {'replaces': [2061]}, {'arch': 'x86_64', 'download_size': 1274450, 'epoch': '2', 'evr': '2:3.96.1-1.mga9', 'from_repo_id': '', 'id': 36235, 'install_size': 3366838, 'name': 'lib64nss3', 'reason': 'External User', 'release': '1.mga9', 'repo_id': 'updates-x86_64', 'version': '3.96.1'}],
                ['Package', 'Upgrade', 'External User', {'replaces': [4178]}, {'arch': 'noarch', 'download_size': 582809, 'epoch': '0', 'evr': '115.6.0-1.mga9', 'from_repo_id': '', 'id': 37398, 'install_size': 644849, 'name': 'thunderbird-it', 'reason': 'External User', 'release': '1.mga9', 'repo_id': 'updates-x86_64', 'version': '115.6.0'}],
                ['Package', 'Remove', 'User', {}, {'arch': 'x86_64', 'download_size': 0, 'epoch': '0', 'evr': '7.2-1.mga9', 'from_repo_id': '<unknown>', 'id': 3376, 'install_size': 3112536, 'name': 'nano', 'reason': 'External User', 'release': '1.mga9', 'repo_id': '@System', 'version': '7.2'}],

                ['Package', 'Replaced', 'External User', {}, {'arch': 'x86_64', 'download_size': 0, 'epoch': '2', 'evr': '2:3.95.0-1.mga9', 'from_repo_id': '<unknown>', 'id': 2061, 'install_size': 3366878, 'name': 'lib64nss3', 'reason': 'External User', 'release': '1.mga9', 'repo_id': '@System', 'version': '3.95.0'}],
                ['Package', 'Replaced', 'External User', {}, {'arch': 'x86_64', 'download_size': 0, 'epoch': '0', 'evr': '115.5.1-1.mga9', 'from_repo_id': '<unknown>', 'id': 4176, 'install_size': 258383164, 'name': 'thunderbird', 'reason': 'External User', 'release': '1.mga9', 'repo_id': '@System', 'version': '115.5.1'}],
                ['Package', 'Replaced', 'External User', {}, {'arch': 'noarch', 'download_size': 0, 'epoch': '0', 'evr': '115.5.1-1.mga9', 'from_repo_id': '<unknown>', 'id': 4178, 'install_size': 645040, 'name': 'thunderbird-it', 'reason': 'External User', 'release': '1.mga9', 'repo_id': '@System', 'version': '115.5.1'}]
              ]
            '''
            if action != 'Replaced':
              self.started_transaction[action][pkg['name']] = [
                misc.pkg_id_to_full_nevra(misc.to_pkg_id(pkg['name'], pkg["epoch"], pkg["version"], pkg["release"], pkg["arch"], pkg["repo_id"])),
                pkg['install_size'],
              ]
            elif pkg['name'] in self.started_transaction['Upgrade'].keys():
              self.started_transaction['Upgrade'][pkg['name']].append(
                misc.pkg_id_to_full_nevra(misc.to_pkg_id(pkg['name'], pkg["epoch"], pkg["version"], pkg["release"], pkg["arch"], pkg["repo_id"])))
        else:
          errors = self.backend.TransactionProblems(sync=True)
          err =  "".join(errors) if isinstance(errors, list) else errors if type(errors) is str else repr(errors);
          common.infoMsgBox({'title'  : _('Build Transaction error',), 'size': (400, 200), 'text' : err.replace("\n", "<br>"), 'richtext' : True })
          logger.warning("Transaction Cancelled: %s", repr(errors))

          # TODO Transaction has errors we should clean it up reload all by now
          self.backend.reloadDaemon()
          self.backend.clear_cache(also_groups=True)
          self.packageQueue.clear()
          self._status = DNFDragoraStatus.STARTUP
          self._enableAction(False)
          return
        offline_requested = False
        offline_finish_action = 'reboot'

        # If status is RUN_TRANSACTION we have already confirmed our transaction into BuildTransaction
        # and we are here most probably for a GPG key confirmed during last transaction
        #TODO dialog to confirm transaction, NOTE that there is no clean transaction if user say no
        if ok and not self.always_yes and self._status != DNFDragoraStatus.RUN_TRANSACTION:
            if len(resolve) >0:
                transaction_result_dlg = dialogs.TransactionResult(self)
                ok = transaction_result_dlg.run(self.started_transaction)
                if not ok:
                    self._enableAction(True)
                    return
                offline_requested = transaction_result_dlg.offline_requested
                offline_finish_action = transaction_result_dlg.offline_finish_action
        elif ok !=0:
          logger.error("Build transaction error %d", ok) #TODO read errors from dnf daemon

        if ok:
          run_options = {}
          if offline_requested:
            run_options['offline'] = True
            self._offline_finish_action_pending = offline_finish_action
            self._offline_finish_action_retries = 0
            self._offline_transaction_running = True
            self._offline_transaction_prepared = False
          else:
            self._offline_finish_action_pending = None
            self._offline_finish_action_retries = 0
            self._offline_transaction_running = False
            self._offline_transaction_prepared = False

          self.infobar.info(_('Applying changes to the system'))
          self._show_trans_dialog()
          self.backend.RunTransaction(run_options)

          self._status = DNFDragoraStatus.RUN_TRANSACTION
        else:
          err =  "".join(resolve) if isinstance(resolve, list) else resolve if type(resolve) is str else repr(resolve);
          common.infoMsgBox({'title'  : _('Build Transaction error',), 'size': (400, 200), 'text' : err.replace("\n", "<br>"), 'richtext' : True })
          logger.warning("Transaction Cancelled: %s", repr(resolve))
          self._enableAction(True)

    def _manageDnfDaemonEvent(self):
      '''
      get events from dnfd client queue
      '''
      rebuild_package_list = False
      try:
        counter = 0
        # On RUNNING we manage UI events, on other status dnfdaeomon let's try to increase
        # dequeuing when we're not in RUNNING then
        count_max = 1000 if self._status != DNFDragoraStatus.RUNNING else 1

        while counter < count_max:
          counter = counter + 1
          item = self.backend.eventQueue.get_nowait()
          event = item['event']
          info = item['value']

          if self._status != DNFDragoraStatus.RUN_TRANSACTION:
            logger.debug("Event received %s - status %s", event, self._status)

          is_dict = isinstance(info, dict)
          if is_dict:
            if 'error' in info.keys() and 'result' in info.keys():
              if info['error']:
                if event == 'RunTransaction' and (self._status == DNFDragoraStatus.RUN_TRANSACTION or self._trans_dialog is not None):
                  self._handle_run_transaction_abort(info['error'])
                  continue
                #got an Exception into trhead loop
                logger.error("Event received %s, %s - status %s", event, info['error'], self._status)
                title = _("Error in status %(status)s on %(event)s")%({'status':self._status, 'event':(event if event else "---")})
                common.warningMsgBox({'title' : title, "size": (400, 200), "text": str(info['error']), "richtext":True})
                # Force return on STARTUP on error
                try:
                  self.backend.reloadDaemon()
                except Exception as reload_err:
                  logger.error("reloadDaemon failed during error recovery: %s", reload_err)
                self.backend.clear_cache(also_groups=True)
                self.packageQueue.clear()
                self._status = DNFDragoraStatus.STARTUP
                self._enableAction(False)
                # force return on error
                return False
              elif info['result']:
                is_list = isinstance(info['result'], list)
                logger.debug("Event received %s, %s - status %s", event, len(info['result']) if is_list else info, self._status)

          if (event == 'Lock') :
            self.backend_locked = info['result']
            logger.info("Event %s received (%s)", event, info['result'])
            if self.backend_locked :
              self._status = DNFDragoraStatus.RUNNING
              self.backend.SetWatchdogState(False, sync=True)
              # Only if expired
              if self._check_MD_cache_expired():
                self.backend.CleanCache()
              else:
                self._start_caching_packages()
            else:
              self._enableAction(self.backend_locked)
              if self._status == DNFDragoraStatus.LOCKING:
                if not info['error']:
                  self._status = DNFDragoraStatus.STARTUP
          elif (event == 'Unlock') :
            logger.info("Event %s received (%s)", event, info['result'])
            self.backend_locked = False
          elif (event == 'ResetSession'):
            logger.info("Event %s received (%s)", event, info['result'])
            # ResetSession has been invoked let's refresh data
            self.backend.clear_cache(also_groups=True)
            self._status = DNFDragoraStatus.STARTUP
            self._enableAction(False)
          elif (event == 'ReloadMetadata'):
            if not info['result']:
              logger.warning("Event %s received (%s)", event, info['result'])
            # ExpireCache has been invoked let's refresh data
            self.backend.clear_cache(also_groups=True)
            self._status = DNFDragoraStatus.RESET_SESSION
            self._enableAction(False)
            self.backend.ResetSession()
          elif (event == 'CleanCache'):
            if not info['result']:
              logger.warning("Event %s received (%s)", event, info['result'])
            self.backend.clear_cache(also_groups=True)
            self._status = DNFDragoraStatus.RELOAD_METADATA
            self._enableAction(False)
            # CleanCache has been invoked let's refresh data => ReloadMetadata
            self.backend.ReloadMetadata()            
          elif (event == 'GetPackages') or (event == 'GetPackages_fd'):
            logger.debug('%s event received: status=%s, pending_filter=%s, has_error=%s',
                        event, self._status, self._caching_filter_pending, bool(info.get('error')))
            
            if not info['error']:
              # Verify this response matches the expected pending filter
              current_pending = self._caching_filter_pending
              
              if current_pending is None:
                logger.warning('GetPackages response received but no pending request tracked. Status=%s', self._status)
                # Try to continue based on status for backward compatibility
                current_pending = 'installed' if self._status == DNFDragoraStatus.CACHING_INSTALLED else \
                                  'updates' if self._status == DNFDragoraStatus.CACHING_UPDATE else \
                                  'available' if self._status == DNFDragoraStatus.CACHING_AVAILABLE else None
              
              if current_pending == 'installed':
                po_list = info['result']
                logger.info('Received %d installed packages', len(po_list))
                # we requested installed for caching
                self._populateCache('installed', po_list)
                self.infobar.set_progress(0.33)
                self._caching_filter_pending = None  # Clear pending before next request
                self._cachingRequest('updates')
              elif current_pending == 'updates':
                po_list = info['result']
                logger.info('Received %d update packages', len(po_list))
                # we requested updates for caching
                self._populateCache('updates', po_list)
                self.infobar.set_progress(0.66)
                
                # Enable/disable "Update All" menu item based on updates availability
                has_updates = len(po_list) > 0
                try:
                    if hasattr(self, 'ActionMenu') and 'update_all' in self.ActionMenu:
                        self.menubar.setItemEnabled(self.ActionMenu['update_all'], has_updates)
                except Exception:
                    pass                
                
                self._caching_filter_pending = None  # Clear pending before next request
                self._cachingRequest('available')
              elif current_pending == 'available':
                po_list = info['result']
                logger.info('Received %d available packages', len(po_list))
                rpm_groups = None
                if self.use_comps :
                  # let's show the dialog with a poll event
                  rpm_groups = self.backend.GetGroups(sync=True)
                self.gIcons = compsicons.CompsIcons(rpm_groups, self.group_icon_path) if self.use_comps else  groupicons.GroupIcons(self.group_icon_path)

                # we requested available for caching
                self.infobar.set_progress(1.0)
                self._populateCache('available', po_list)
                self._caching_filter_pending = None  # Clear pending
                self._status = DNFDragoraStatus.RUNNING

                if not self._runtime_option_managed and 'install' in self.options.keys() :
                  # Convert relative RPM file paths to absolute paths
                  pkgs = []
                  for item in self.options['install']:
                    if item.endswith('.rpm') and not os.path.isabs(item):
                      # It's a relative RPM file path, convert to absolute
                      pkgs.append(os.path.abspath(item))
                    else:
                      # It's either a package name or already an absolute path
                      pkgs.append(item)

                  self.backend.Install(pkgs, sync=True)
                  self._buildTransaction()
                  self._runtime_option_managed = True
                  return

                if not self._runtime_option_managed and 'show' in self.options.keys() :
                  self._search_text = self.options['show']
                  self._search_nevra = True
                  self._search_scope = 'all'
                  self._runtime_option_managed = True
                  self._updateSearchState()
                  self._searchPackages()

                if not self._runtime_option_managed and 'remove' in self.options.keys() :
                  pkgs = " ".join(self.options['remove'])
                  self.backend.Remove(pkgs, sync=True)
                  self._buildTransaction()
                  self._runtime_option_managed = True
                  return

                self._enableAction(True)
                filter = self._filterNameSelected()
                self.checkAllUpdateButton.setEnabled(filter == 'to_update')

                if self._search_refresh_pending:
                  logger.debug("Search refresh pending after cache rebuild; rerunning saved search with stored dialog options")
                  rebuild_package_list = self._rebuildPackageListWithSearchGroup()
                else:
                  sel = self.tree.selectedItem()
                  if sel :
                    rebuild_package_list = self._rebuildPackageListWithSearchGroup()
                  else:
                    rebuild_package_list = True
                self.infobar.reset_all()
                # Defensive reset for Qt/GNOME Wayland startup path:
                # avoid leaving a stale busy cursor after caching completes.
                MUI.YUI.app().normalCursor()
              else:
                logger.error('GetPackages response for unexpected filter: %s (status=%s)',
                            current_pending, self._status)
                self._caching_filter_pending = None
            else:
              logger.error("GetPackages error for filter=%s: %s", self._caching_filter_pending, info['error'])
              self._caching_filter_pending = None  # Clear pending on error
              MUI.YUI.app().normalCursor()
              raise UIError(str(info['error']))

          elif (event == 'RESearch'):
            if not info['error']:
              pkgs = None
              packages = None
              if self.newest_only:
                # Sort by (name, arch, EVR) using the RPM version-comparison
                # algorithm so that, within each (name, arch) group, the newest
                # package comes first after the reverse sort.
                # Using only p.name as dedup key was wrong: packages with the
                # same name but different arches (e.g. glibc.x86_64 and
                # glibc.i686) must be kept independently.
                pkgs = sorted(info['result'],
                              key=cmp_to_key(misc.rpm_pkg_evr_cmp),
                              reverse=True)
                seen = set()
                packages = []
                for p in pkgs:
                  key = (p.name, p.arch)
                  if key not in seen:
                    packages.append(p)
                    seen.add(key)
              else:
                 packages = info['result']
              self._showSearchResult(packages, createTreeItem=True)
            else:
              self._showErrorAndContinue(_("Search error using regular expression"), info['error'])
              logger.error("Search error: %s", info['error'])

          elif (event == 'Search'):
            if not info['error']:
              pkgs = None
              packages = self.backend.make_pkg_object_with_attr(info['result'])
              logger.debug("Search event returned %d package rows", len(info['result']))
              self._showSearchResult(packages, createTreeItem=True)
            else:
              logger.error("Search error: %s", info['error'])
              raise UIError(str(info['error']))

          elif (event == 'OnRepoMetaDataProgress'):
            self._OnRepoMetaDataProgress(info['name'], info['frac'])
          elif (event == 'BuildTransaction'):
            self._OnBuildTransaction(info)
          elif (event == 'OnTransactionVerifyStart'):
            self._OnTransactionVerifyStart(info['session_object_path'], info['total'])
          elif (event == 'OnTransactionVerifyProgress'):
            self._OnTransactionVerifyProgress(info['session_object_path'], info['processed'], info['total'])
          elif (event == 'OnTransactionVerifyStop'):
            self._OnTransactionVerifyStop(info['session_object_path'], info['total'])
          elif (event == 'OnTransactionActionStart'):
              self._OnTransactionActionStart(info['session_object_path'], info['nevra'], info['action'], info['total'])
          elif (event == 'OnTransactionActionProgress'):
              self._OnTransactionActionProgress(info['session_object_path'], info['nevra'], info['processed'], info['total'])
          elif (event == 'OnTransactionActionStop'):
              self._OnTransactionActionStop(info['session_object_path'], info['nevra'], info['total'])
          elif (event == 'OnTransactionElemProgress'):
              self._OnTransactionElemProgress(info['session_object_path'], info['nevra'], info['processed'], info['total'])
          elif (event == 'OnTransactionTransactionStart'):
              self._OnTransactionTransactionStart(info['session_object_path'], info['total'])
          elif (event == 'OnTransactionTransactionProgress'):
              self._OnTransactionTransactionProgress(info['session_object_path'], info['processed'], info['total'])
          elif (event == 'OnTransactionTransactionStop'):
              self._OnTransactionTransactionStop(info['session_object_path'], info['total'])
          elif (event == 'OnTransactionScriptStart'):
              self._OnTransactionScriptStart(info['session_object_path'], info['nevra'], info['scriptlet_type'])
          elif (event == 'OnTransactionScriptStop'):
              self._OnTransactionScriptStop(info['session_object_path'], info['nevra'], info['scriptlet_type'], info['return_code'])
          elif (event == 'OnTransactionScriptError'):
              self._OnTransactionScriptError(info['session_object_path'], info['nevra'], info['scriptlet_type'], info['return_code'])
          elif  (event == 'OnTransactionAfterComplete')  or \
               (event == 'OnTransactionTimeoutEvent')   or \
               (event == 'OnTransactionUnpackError'):
            self._OnTransactionEvent(event, info)
          elif (event == 'OnRPMProgress'):
            self._OnRPMProgress(info['package'], info['action'], info['te_current'],
                                info['te_total'], info['ts_current'], info['ts_total'])
          elif (event == 'OnGPGImport'):
            self._OnGPGImport(info['session_object_path'], info['key_id'],
                              info['user_ids'], info['key_fingerprint'],
                              info['key_url'], info['timestamp'])
          elif (event == 'OnDownloadStart'):
            logger.debug(info)
            self._OnDownloadStart(info['session_object_path'], info['download_id'], info['description'], info['total_to_download'])
          elif (event == 'OnDownloadProgress'):
            self._OnDownloadProgress(info['session_object_path'], info['download_id'], info['total_to_download'], info['downloaded'])
          elif (event == 'OnDownloadEnd'):
            logger.debug(info)
            self._OnDownloadEnd(info['session_object_path'], info['download_id'], info['status'], info['error'])
          elif (event == 'OnErrorMessage'):
            logger.warning(info)
            self._OnErrorMessage(info['session_object_path'], info['download_id'], info['error'], info['url'], info['metadata'])
          elif (event == 'SetEnabledRepos') or (event == 'SetDisabledRepos'):
            logger.debug("%s - %s", event, info['result'])
            self.backend.clear_cache(also_groups=True)
            self._status = DNFDragoraStatus.STARTUP
            self._enableAction(False)
            # Enabled repositories are changes we need to force caching again
            self.backend.ResetSession()
          else:
            logger.warning("Unmanaged event received %s - info %s", event, str(info))

      except Empty:
          self._try_finalize_offline_finish_action()
          if self._status == DNFDragoraStatus.STARTUP:
            self._status = DNFDragoraStatus.RUNNING
            self._start_caching_packages()
          elif self._status == DNFDragoraStatus.RESET_SESSION:
            # RunTransaction (do_transaction) is fire-and-forget: its D-Bus ack
            # clears _sent without queuing any event, and it arrives AFTER the
            # OnTransactionAfterComplete signal. Poll on each timer tick until
            # _sent is cleared before issuing ResetSession.
            if not self.backend._sent:
              logger.debug("RESET_SESSION: _sent cleared, issuing ResetSession")
              self.backend.ResetSession()


      return rebuild_package_list

    def quit(self):
        self.running = False
