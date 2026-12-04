// Native macOS Stay-Open Cocoa Applet + WKWebView shell for iCloud Vault
ObjC.import("Cocoa");
ObjC.import("WebKit");
ObjC.import("Foundation");

// Ensure WKWebView class is loaded before registering ObjC subclasses
$.WKWebView;

var mainWebView = null;
var mainWindow = null;
var nativeHandler = null;
var backendTask = null;
var backendPort = "";
var backendToken = "";
var portFilePath = "";
var isRegistered = false;

function isPresent(obj) {
  return Boolean(obj) && (typeof obj.isNil !== "function" || !obj.isNil());
}

function envVar(name, fallback) {
  var env = $.NSProcessInfo.processInfo.environment;
  var val = env.objectForKey(name);
  return isPresent(val) ? ObjC.unwrap(val) : fallback;
}

function stopBackend() {
  if (backendTask) {
    try {
      if (backendTask.isRunning) {
        backendTask.terminate;
      }
    } catch (e) {}
    backendTask = null;
  }
  if (portFilePath) {
    try {
      $.NSFileManager.defaultManager.removeItemAtPathError(portFilePath, $());
    } catch (e) {}
    portFilePath = "";
  }
}

function showErrorAlert(title, message) {
  var alert = $.NSAlert.alloc.init;
  alert.messageText = title;
  alert.informativeText = message;
  alert.alertStyle = $.NSAlertStyleCritical;
  alert.runModal;
}

function startBackendServer() {
  var presetUrl = envVar("ICLOUD_VAULT_URL", "");
  if (presetUrl) {
    return presetUrl;
  }

  var fm = $.NSFileManager.defaultManager;
  var resDir = ObjC.unwrap($.NSBundle.mainBundle.resourcePath);
  var srcDir = resDir + "/src";

  var pyBin = "/opt/homebrew/opt/icloudpd/libexec/bin/python";
  if (!fm.isExecutableFileAtPath(pyBin)) {
    pyBin = "/opt/homebrew/bin/python3";
  }
  if (!fm.isExecutableFileAtPath(pyBin)) {
    showErrorAlert(
      "Python Runtime Not Found",
      "Expected icloudpd Python runtime at /opt/homebrew/opt/icloudpd/libexec/bin/python."
    );
    return null;
  }

  var homeDir = ObjC.unwrap($.NSHomeDirectory());
  var tmpDir = ObjC.unwrap($.NSTemporaryDirectory());
  var logDir = homeDir + "/Library/Logs/iCloudVault";
  var logOk = fm.createDirectoryAtPathWithIntermediateDirectoriesAttributesError(
    logDir,
    true,
    $(),
    $()
  );
  var logPath = logOk ? logDir + "/app_backend.log" : tmpDir + "icloudvault_backend.log";
  if (!fm.fileExistsAtPath(logPath)) {
    fm.createFileAtPathContentsAttributes(logPath, $.NSData.data, $());
  }
  var logHandle = $.NSFileHandle.fileHandleForWritingAtPath(logPath);
  if (isPresent(logHandle)) {
    logHandle.truncateFileAtOffset(0);
  }

  var myPid = $.NSProcessInfo.processInfo.processIdentifier;
  portFilePath = tmpDir + "icloudvault_" + myPid + ".port";
  try {
    fm.removeItemAtPathError(portFilePath, $());
  } catch (e) {}

  var token = ObjC.unwrap($.NSUUID.UUID.UUIDString);

  var envDict = $.NSMutableDictionary.dictionaryWithDictionary(
    $.NSProcessInfo.processInfo.environment
  );
  envDict.setObjectForKey(srcDir, "PYTHONPATH");
  envDict.setObjectForKey("1", "PYTHONUNBUFFERED");

  var task = $.NSTask.alloc.init;
  task.executableURL = $.NSURL.fileURLWithPath(pyBin);
  task.arguments = $([
    "-u",
    "-m",
    "backend.server",
    "--host",
    "127.0.0.1",
    "--port",
    "0",
    "--port-file",
    portFilePath,
    "--token",
    token,
    "--parent-pid",
    String(myPid),
  ]);
  task.environment = envDict;
  if (isPresent(logHandle)) {
    task.standardOutput = logHandle;
    task.standardError = logHandle;
  }

  var started = task.launchAndReturnError($());
  if (!started) {
    showErrorAlert("Failed to Start Backend", "Could not launch Python server process.");
    return null;
  }
  backendTask = task;

  var boundPort = "";
  for (var i = 0; i < 100; i++) {
    if (!task.isRunning) {
      break;
    }
    if (fm.fileExistsAtPath(portFilePath)) {
      var raw = $.NSString.stringWithContentsOfFileEncodingError(
        portFilePath,
        $.NSUTF8StringEncoding,
        $()
      );
      if (isPresent(raw)) {
        var trimmed = ObjC.unwrap(raw).trim();
        if (/^\d+$/.test(trimmed)) {
          boundPort = trimmed;
          break;
        }
      }
    }
    $.NSThread.sleepForTimeInterval(0.1);
  }

  if (!boundPort) {
    stopBackend();
    showErrorAlert(
      "Backend Startup Timed Out",
      "The local iCloud Downloader server failed to start. Check " + logPath + " for details."
    );
    return null;
  }

  backendPort = boundPort;
  backendToken = token;
  return "http://127.0.0.1:" + boundPort + "/?token=" + encodeURIComponent(token);
}

function dispatchNativeUiEvent(eventObj) {
  if (!backendPort || !backendToken) return;
  try {
    var payload = JSON.stringify(eventObj);
    var nsData = $(payload).dataUsingEncoding($.NSUTF8StringEncoding);
    if (!isPresent(nsData)) return;

    var inPipe = $.NSPipe.pipe;
    var devNull = $.NSFileHandle.fileHandleWithNullDevice;
    var task = $.NSTask.alloc.init;
    task.executableURL = $.NSURL.fileURLWithPath("/usr/bin/curl");
    task.arguments = $([
      "-s",
      "-o",
      "/dev/null",
      "--connect-timeout",
      "1",
      "--max-time",
      "2",
      "-X",
      "POST",
      "-H",
      "Content-Type: application/json",
      "-H",
      "X-Vault-Token: " + backendToken,
      "--data-binary",
      "@-",
      "http://127.0.0.1:" + backendPort + "/api/native/ui-event",
    ]);
    task.standardInput = inPipe;
    task.standardOutput = devNull;
    task.standardError = devNull;
    if (task.launchAndReturnError($())) {
      inPipe.fileHandleForWriting.writeData(nsData);
      inPipe.fileHandleForWriting.closeFile;
    }
  } catch (e) {}
}

function handleNativeMessage(msg) {
  var action = msg && msg.action ? String(msg.action) : "";
  if (action === "pickFolder") {
    var panel = $.NSOpenPanel.openPanel;
    panel.title = "Choose Backup Folder or Drive";
    panel.prompt = "Select Destination";
    panel.canChooseFiles = false;
    panel.canChooseDirectories = true;
    panel.canCreateDirectories = true;
    panel.allowsMultipleSelection = false;
    var startPath = msg.currentPath || "/Volumes";
    if ($.NSFileManager.defaultManager.fileExistsAtPath(startPath)) {
      panel.directoryURL = $.NSURL.fileURLWithPath(startPath);
    }
    var res = panel.runModal;
    if (res === $.NSModalResponseOK && isPresent(panel.URL)) {
      var chosen = ObjC.unwrap(panel.URL.path);
      dispatchNativeUiEvent({ action: "folderPicked", path: chosen });
    }
  } else if (action === "saveFile") {
    var savePanel = $.NSSavePanel.savePanel;
    savePanel.title = "Export Backup Report";
    savePanel.nameFieldStringValue = msg.filename || "icloud_vault_report.csv";
    var saveRes = savePanel.runModal;
    if (saveRes === $.NSModalResponseOK && isPresent(savePanel.URL)) {
      var str = $(String(msg.content || ""));
      var ok = str.writeToURLAtomicallyEncodingError(
        savePanel.URL,
        true,
        $.NSUTF8StringEncoding,
        $()
      );
      var savedPath = ObjC.unwrap(savePanel.URL.path);
      dispatchNativeUiEvent({ action: "fileSaved", ok: Boolean(ok), path: savedPath });
    }
  } else if (action === "revealInFinder") {
    var targetPath = msg.path ? String(msg.path) : "";
    if (targetPath && $.NSFileManager.defaultManager.fileExistsAtPath(targetPath)) {
      var url = $.NSURL.fileURLWithPath(targetPath);
      $.NSWorkspace.sharedWorkspace.activateFileViewerSelectingURLs($([url]));
    }
  } else if (action === "openFolder") {
    var folderPath = msg.path ? String(msg.path) : "";
    if (folderPath && $.NSFileManager.defaultManager.fileExistsAtPath(folderPath)) {
      $.NSWorkspace.sharedWorkspace.openURL($.NSURL.fileURLWithPath(folderPath));
    }
  }
}

function ensureRegisteredSubclass() {
  if (isRegistered) return;
  ObjC.registerSubclass({
    name: "VaultNativeHandler",
    superclass: "NSObject",
    methods: {
      "userContentController:didReceiveScriptMessage:": {
        types: ["void", ["id", "id"]],
        implementation: function (_controller, message) {
          try {
            var body = ObjC.deepUnwrap(message.body);
            handleNativeMessage(body);
          } catch (err) {}
        },
      },
      "windowWillClose:": {
        types: ["void", ["id"]],
        implementation: function () {
          stopBackend();
          $.NSApplication.sharedApplication.terminate($());
        },
      },
      "reloadPage:": {
        types: ["void", ["id"]],
        implementation: function () {
          if (mainWebView) {
            mainWebView.reload;
          }
        },
      },
      "openSettingsTab:": {
        types: ["void", ["id"]],
        implementation: function () {
          dispatchNativeUiEvent({ action: "openSettings" });
        },
      },
      "chooseDestination:": {
        types: ["void", ["id"]],
        implementation: function () {
          dispatchNativeUiEvent({ action: "pickDestination" });
        },
      },
      "setupMenusTimer:": {
        types: ["void", ["id"]],
        implementation: function () {
          try {
            ensureMenus(nativeHandler);
          } catch (e) {}
        },
      },
      "validateMenuItem:": {
        types: ["bool", ["id"]],
        implementation: function () {
          return true;
        },
      },
    },
  });
  isRegistered = true;
}

function ensureMenus(handler) {
  if (!handler) return;
  var app = $.NSApplication.sharedApplication;
  var mainMenu = app.mainMenu;
  if (!isPresent(mainMenu)) {
    mainMenu = $.NSMenu.alloc.init;
    app.mainMenu = mainMenu;
  }

  // App menu: bind built-in or new Settings… (Cmd+,) item following macOS HIG
  if (mainMenu.numberOfItems > 0) {
    var appSubmenu = mainMenu.itemAtIndex(0).submenu;
    if (isPresent(appSubmenu)) {
      appSubmenu.autoenablesItems = false;
      var settingsItem = null;
      var count = appSubmenu.numberOfItems;
      for (var i = 0; i < count; i++) {
        var it = appSubmenu.itemAtIndex(i);
        var title = ObjC.unwrap(it.title) || "";
        var key = ObjC.unwrap(it.keyEquivalent) || "";
        if (title.indexOf("Settings") === 0 || title.indexOf("Preferences") === 0 || key === ",") {
          settingsItem = it;
          break;
        }
      }
      if (!settingsItem) {
        settingsItem = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(
          "Settings…",
          "openSettingsTab:",
          ","
        );
        var insertIdx = Math.min(1, appSubmenu.numberOfItems);
        appSubmenu.insertItemAtIndex($.NSMenuItem.separatorItem, insertIdx);
        appSubmenu.insertItemAtIndex(settingsItem, insertIdx + 1);
      }
      settingsItem.title = "Settings…";
      settingsItem.target = handler;
      settingsItem.action = "openSettingsTab:";
      settingsItem.keyEquivalent = ",";
      settingsItem.enabled = true;

      // Keep standard App menu actions enabled when autoenablesItems is false
      for (var j = 0; j < appSubmenu.numberOfItems; j++) {
        var menuIt = appSubmenu.itemAtIndex(j);
        if (menuIt !== settingsItem && !menuIt.isSeparatorItem) {
          var t = ObjC.unwrap(menuIt.title) || "";
          if (t.indexOf("About") === 0 || t.indexOf("Hide") === 0 || t.indexOf("Show") === 0 || t.indexOf("Quit") === 0) {
            menuIt.enabled = true;
          }
        }
      }
    }
  }

  var existingFile = mainMenu.itemWithTitle("File");
  if (!isPresent(existingFile)) {
    var fileMenuItem = $.NSMenuItem.alloc.init;
    var fileMenu = $.NSMenu.alloc.initWithTitle("File");
    fileMenu.autoenablesItems = false;
    var destItem = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(
      "Choose Destination…",
      "chooseDestination:",
      "o"
    );
    destItem.target = handler;
    destItem.enabled = true;
    fileMenu.addItem(destItem);
    fileMenu.addItem($.NSMenuItem.separatorItem);
    fileMenu.addItemWithTitleActionKeyEquivalent("Close Window", "performClose:", "w");
    fileMenuItem.submenu = fileMenu;
    mainMenu.addItem(fileMenuItem);
  } else if (isPresent(existingFile.submenu)) {
    var fsub = existingFile.submenu;
    if (!isPresent(fsub.itemWithTitle("Choose Destination…"))) {
      var dItem = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(
        "Choose Destination…",
        "chooseDestination:",
        "o"
      );
      dItem.target = handler;
      dItem.enabled = true;
      fsub.insertItemAtIndex(dItem, 0);
      fsub.insertItemAtIndex($.NSMenuItem.separatorItem, 1);
    }
  }

  if (!isPresent(mainMenu.itemWithTitle("Edit"))) {
    var editMenuItem = $.NSMenuItem.alloc.init;
    var editMenu = $.NSMenu.alloc.initWithTitle("Edit");
    editMenu.addItemWithTitleActionKeyEquivalent("Undo", "undo:", "z");
    editMenu.addItemWithTitleActionKeyEquivalent("Redo", "redo:", "Z");
    editMenu.addItem($.NSMenuItem.separatorItem);
    editMenu.addItemWithTitleActionKeyEquivalent("Cut", "cut:", "x");
    editMenu.addItemWithTitleActionKeyEquivalent("Copy", "copy:", "c");
    editMenu.addItemWithTitleActionKeyEquivalent("Paste", "paste:", "v");
    editMenu.addItemWithTitleActionKeyEquivalent("Select All", "selectAll:", "a");
    editMenuItem.submenu = editMenu;
    mainMenu.addItem(editMenuItem);
  }

  if (!isPresent(mainMenu.itemWithTitle("View"))) {
    var viewMenuItem = $.NSMenuItem.alloc.init;
    var viewMenu = $.NSMenu.alloc.initWithTitle("View");
    var reloadItem = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(
      "Reload Home",
      "reloadPage:",
      "r"
    );
    viewMenu.autoenablesItems = false;
    reloadItem.target = handler;
    reloadItem.enabled = true;
    viewMenu.addItem(reloadItem);
    viewMenu.addItemWithTitleActionKeyEquivalent("Enter Full Screen", "toggleFullScreen:", "f");
    viewMenuItem.submenu = viewMenu;
    mainMenu.addItem(viewMenuItem);
  }

  if (!isPresent(mainMenu.itemWithTitle("Window"))) {
    var winMenuItem = $.NSMenuItem.alloc.init;
    var winMenu = $.NSMenu.alloc.initWithTitle("Window");
    winMenu.addItemWithTitleActionKeyEquivalent("Minimize", "performMiniaturize:", "m");
    winMenu.addItemWithTitleActionKeyEquivalent("Zoom", "performZoom:", "");
    winMenuItem.submenu = winMenu;
    mainMenu.addItem(winMenuItem);
  }
}

function openMainWindow() {
  var app = $.NSApplication.sharedApplication;
  if (mainWindow) {
    mainWindow.makeKeyAndOrderFront($());
    app.activateIgnoringOtherApps(true);
    return;
  }

  var serverUrl = startBackendServer();
  if (!serverUrl) {
    app.terminate($());
    return;
  }

  ensureRegisteredSubclass();
  nativeHandler = $.VaultNativeHandler.alloc.init;
  var handler = nativeHandler;
  ensureMenus(handler);
  $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(0.3, handler, "setupMenusTimer:", $(), false);
  $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(1.5, handler, "setupMenusTimer:", $(), false);

  var scr = $.NSScreen.mainScreen;
  var screenFrame = isPresent(scr) ? scr.visibleFrame : $.NSMakeRect(0, 0, 1440, 900);
  var width = Math.min(1340, Math.max(1080, screenFrame.size.width * 0.86));
  var height = Math.min(860, Math.max(700, screenFrame.size.height * 0.88));
  var originX = screenFrame.origin.x + (screenFrame.size.width - width) / 2;
  var originY = screenFrame.origin.y + (screenFrame.size.height - height) / 2;

  var styleMask =
    $.NSWindowStyleMaskTitled |
    $.NSWindowStyleMaskClosable |
    $.NSWindowStyleMaskMiniaturizable |
    $.NSWindowStyleMaskResizable;

  mainWindow = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
    $.NSMakeRect(originX, originY, width, height),
    styleMask,
    $.NSBackingStoreBuffered,
    false
  );
  mainWindow.title = "iCloud Downloader";
  mainWindow.minSize = $.NSMakeSize(480, 480);
  mainWindow.titlebarAppearsTransparent = true;
  mainWindow.setFrameAutosaveName("ICloudVaultMainWindow");
  mainWindow.delegate = handler;
  mainWindow.collectionBehavior = $.NSWindowCollectionBehaviorFullScreenPrimary;

  var cfg = $.WKWebViewConfiguration.alloc.init;
  cfg.userContentController.addScriptMessageHandlerName(handler, "native");
  try {
    cfg.preferences.setValueForKey($(true), "developerExtrasEnabled");
  } catch (e) {}

  var contentBounds = mainWindow.contentView.bounds;
  mainWebView = $.WKWebView.alloc.initWithFrameConfiguration(contentBounds, cfg);
  mainWebView.autoresizingMask = $.NSViewWidthSizable | $.NSViewHeightSizable;
  mainWindow.contentView.addSubview(mainWebView);

  var nsUrl = $.NSURL.URLWithString(serverUrl);
  mainWebView.loadRequest($.NSURLRequest.requestWithURL(nsUrl));

  mainWindow.makeKeyAndOrderFront($());
  app.activateIgnoringOtherApps(true);
}

// Entrypoints invoked by osacompile stay-open applet
function run() {
  openMainWindow();
}

function reopen() {
  openMainWindow();
}

function quit() {
  stopBackend();
  return true;
}
