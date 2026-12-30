#if AX_HELPER_SELF_TEST
import ApplicationServices
import Foundation

private typealias Check = (Bool, String) -> Void

// Only the self-test build can supply an offline AX tree. Elements are opaque
// handles, never queried through the system while a fixture is installed.
var testAX: AXFixture?

final class AXFixture {
    let app = AXUIElementCreateApplication(1)
    private var attributes: [ObjectIdentifier: [String: AnyObject]] = [:]
    var onRead: ((AXUIElement, String) -> AXError)?
    var onActions: ((AXUIElement) -> AXError)?
    var perform: (AXUIElement, String) -> AXError = { _, _ in .actionUnsupported }
    var setError: AXError = .success

    subscript(_ el: AXUIElement, _ name: String) -> AnyObject? {
        get { attributes[ObjectIdentifier(el)]?[name] }
        set { attributes[ObjectIdentifier(el), default: [:]][name] = newValue }
    }

    func node(_ role: String, _ children: [AXUIElement] = [], id: String = "", desc: String = "") -> AXUIElement {
        let el = AXUIElementCreateApplication(pid_t(attributes.count + 2))
        self[el, kAXRoleAttribute] = role as NSString
        self[el, kAXChildrenAttribute] = children as NSArray
        self[el, kAXIdentifierAttribute] = id as NSString
        self[el, kAXDescriptionAttribute] = desc as NSString
        if role == "AXWindow" {
            self[el, kAXSubroleAttribute] = "AXStandardWindow" as NSString
            self[app, kAXWindowsAttribute] = [el] as NSArray
        }
        return el
    }

    func readRaw(_ el: AXUIElement, _ name: String) -> (error: AXError, value: AnyObject?) {
        if let err = onRead?(el, name), err != .success { return (err, nil) }
        if let val = self[el, name] { return (.success, val) }
        return (.noValue, nil)
    }

    func actions(_ el: AXUIElement) -> [String] {
        if let err = onActions?(el), !axReadSucceeded(err) { return [] }
        return []
    }

    func setValue(_ el: AXUIElement, _ value: CFTypeRef) -> AXError {
        if setError == .success { self[el, kAXValueAttribute] = value }
        return setError
    }
}

private func testAXReads(_ check: Check) {
    check(!isAxReadFailure(.failure, attribute: kAXIdentifierAttribute), "unset AXIdentifier")
    for name in [kAXRoleAttribute, kAXChildrenAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
                 kAXValueAttribute, kAXHelpAttribute, kAXEnabledAttribute, kAXWindowsAttribute] {
        check(isAxReadFailure(.failure, attribute: name), "failed read of \(name)")
    }
    check(isAxReadFailure(.failure), "failed action names read")
    for err in [AXError.cannotComplete, .invalidUIElement] {
        check(isAxReadFailure(err, attribute: kAXIdentifierAttribute), "AXIdentifier error \(err.rawValue)")
        check(isAxReadFailure(err), "action names error \(err.rawValue)")
    }
    for err in [AXError.success, .noValue, .attributeUnsupported, .apiDisabled] {
        check(!isAxReadFailure(err), "do not count AX result \(err.rawValue)")
    }
    let failuresBefore = axReadFailures
    check(!axReadSucceeded(.failure, attribute: kAXIdentifierAttribute) && axReadFailures == failuresBefore,
          "missing identifier returns no value without truncating the scan")
    check(!axReadSucceeded(.failure, attribute: kAXEnabledAttribute) && axReadFailures == failuresBefore + 1,
          "F-34 kAXEnabledAttribute failure increments axReadFailures")
    check(!axReadSucceeded(.attributeUnsupported, attribute: kAXEnabledAttribute) && axReadFailures == failuresBefore + 1,
          "F-34 omitted kAXEnabledAttribute does not increment axReadFailures")
    check(!axReadSucceeded(.noValue, attribute: kAXEnabledAttribute) && axReadFailures == failuresBefore + 1,
          "F-34 noValue kAXEnabledAttribute does not increment axReadFailures")
    check(!axReadSucceeded(.failure) && axReadFailures == failuresBefore + 2, "action read failure truncates the scan")
    check(lastAxReadFailureDetail == "AXEnabled:-25200", "first AX failure detail recorded")

    // Stop at the root and supply synthetic read results without querying the live AX tree.
    let scanRoot = AXUIElementCreateSystemWide()
    let failedScan = walkAX(scanRoot, maxDepth: 0) { _, _ in
        _ = axReadSucceeded(.cannotComplete, attribute: kAXChildrenAttribute)
        _ = axReadSucceeded(.failure, attribute: kAXRoleAttribute)
        return .stop
    }
    check(failedScan && lastAxReadFailureDetail == "AXChildren:-25204", "first AX failure in this scan")
    let completeScan = walkAX(scanRoot, maxDepth: 0) { _, _ in .stop }
    check(!completeScan && lastAxReadFailureDetail == nil, "next scan clears AX failure detail")

    // F-31: Nested and sequential walkAX calls inside an active failure-tracked scope preserve the first failure detail.
    let nestedFailed = walkAX(scanRoot, maxDepth: 0) { _, _ in
        _ = axReadSucceeded(.cannotComplete, attribute: kAXChildrenAttribute)
        let inner = walkAX(scanRoot, maxDepth: 0) { _, _ in .stop }
        check(!inner, "F-31 inner walkAX succeeds")
        return .stop
    }
    check(nestedFailed && lastAxReadFailureDetail == "AXChildren:-25204",
          "F-31 nested walkAX preserves outer failure detail")
    withAXFailureTracking {
        _ = walkAX(scanRoot, maxDepth: 0) { _, _ in
            _ = axReadSucceeded(.invalidUIElement, attribute: kAXRoleAttribute)
            return .stop
        }
        let second = walkAX(scanRoot, maxDepth: 0) { _, _ in .stop }
        check(!second && lastAxReadFailureDetail == "AXRole:-25202",
              "F-31 sequential walkAX in tracked block preserves prior failure detail")
    }
    let resetScan = walkAX(scanRoot, maxDepth: 0) { _, _ in .stop }
    check(!resetScan && lastAxReadFailureDetail == nil, "F-31 subsequent top-level walkAX still resets detail")

    // F-02: geminiRoot .cannotComplete backs off/retries and never latches axApiDisabled or emits code 10.
    do {
        let tree = AXFixture()
        testAX = tree
        defer { testAX = nil }
        let child = tree.node("AXStaticText", desc: "hello")
        let window = tree.node("AXWindow", [child])
        var rootAttempts = 0
        tree.onRead = { el, attr in
            if el === tree.app && attr == kAXWindowsAttribute {
                rootAttempts += 1
                return rootAttempts == 1 ? .cannotComplete : .success
            }
            return .success
        }
        let beforeTransient = axReadFailures
        let recovered = axAttr(tree.app, kAXWindowsAttribute, geminiRoot: true, rootRetryDelayUs: 0) as? [AXUIElement]
        check(recovered?.first === window && rootAttempts == 2 && !axApiDisabled && axReadFailures == beforeTransient,
              "F-02 transient geminiRoot .cannotComplete recovers without latching axApiDisabled")

        rootAttempts = 0
        tree.onRead = { el, attr in
            if el === tree.app && attr == kAXWindowsAttribute {
                rootAttempts += 1
                return .cannotComplete
            }
            return .success
        }
        let beforePersistent = axReadFailures
        let persistent = axAttr(tree.app, kAXWindowsAttribute, geminiRoot: true, rootRetryDelayUs: 0)
        check(persistent == nil && rootAttempts == 2 && !axApiDisabled &&
              axReadFailures == beforePersistent + 1 &&
              lastAxReadFailureDetail == "AXWindows:-25204" &&
              axScanFailure(JSONResult(ok: true, code: 0)).code == 14,
              "F-02 persistent geminiRoot .cannotComplete does not latch axApiDisabled or emit code 10")

        tree.onRead = nil
        check(getMainWindow(tree.app) === window && !axApiDisabled,
              "F-02 subsequent getMainWindow recovers after persistent .cannotComplete")

        // F-33: dumpAXTree returns truncated Bool and dumpWindowAX reports code 14 on incomplete scan.
        let cleanDump = dumpWindowAX(window)
        check(cleanDump.ok && cleanDump.code == 0 && (cleanDump.dump?.count ?? 0) == 2,
              "F-33 clean dump returns ok=true code=0")
        tree.onRead = { el, attr in el === child && attr == kAXDescriptionAttribute ? .cannotComplete : .success }
        var partialLines: [String] = []
        let truncated = dumpAXTree(window, lines: &partialLines)
        check(truncated && !partialLines.isEmpty, "F-33 dumpAXTree returns true when truncated by AX failure")
        let failedDump = dumpWindowAX(window)
        check(!failedDump.ok && failedDump.code == 14 && failedDump.error == "AX 树读取不完整或已截断" &&
              !(failedDump.dump?.isEmpty ?? true),
              "F-33 truncated dump reports code 14 while keeping partial lines")
    }

    var budget = 1
    check(takeAXNode(&budget) && !takeAXNode(&budget) && !axApiDisabled, "node limit is local")
    for _ in 0..<5 { _ = axReadSucceeded(.cannotComplete) }
    budget = 1
    check(takeAXNode(&budget) && !axApiDisabled, "child timeouts do not stop a subsequent scan")

    // F-30: Single-IPC value parsers for axBool / axDouble.
    check(parseAXBool(true as AnyObject) == true && parseAXBool(false as AnyObject) == false, "F-30 parseAXBool Bool")
    check(parseAXBool(NSNumber(value: 1)) == true && parseAXBool(NSNumber(value: 0)) == false, "F-30 parseAXBool NSNumber")
    check(parseAXBool("true" as AnyObject) == nil && parseAXBool(nil) == nil, "F-30 parseAXBool non-bool")
    check(parseAXDouble(NSNumber(value: 0.75)) == 0.75 && parseAXDouble("0.25" as AnyObject) == 0.25, "F-30 parseAXDouble valid")
    check(parseAXDouble("abc" as AnyObject) == nil && parseAXDouble(nil) == nil, "F-30 parseAXDouble invalid")
}

private func testSidebarSelection(_ check: Check) {
    for err in [AXError.attributeUnsupported, .invalidUIElement] {
        check(isRetryableStaleSidebarPressError(err), "retry stale sidebar press \(err.rawValue)")
    }
    for err in [AXError.success, .failure, .apiDisabled, .cannotComplete, .actionUnsupported] {
        check(!isRetryableStaleSidebarPressError(err), "do not retry sidebar press \(err.rawValue)")
    }
    check(isToleratedSidebarPressError(.success), "successful sidebar press")
    check(isToleratedSidebarPressError(.failure), "verify sidebar selection after AX failure")
    for err in [AXError.apiDisabled, .cannotComplete, .invalidUIElement, .attributeUnsupported, .actionUnsupported, .notImplemented] {
        check(!isToleratedSidebarPressError(err), "reject sidebar press error \(err.rawValue)")
    }

    func encodedResult(_ result: JSONResult) -> [String: Any]? {
        guard let data = try? JSONEncoder().encode(result) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }
    var switchResult = JSONResult(ok: false, code: 14)
    check(encodedResult(switchResult)?.keys.contains("switch_diag") == false, "omit nil switch_diag")
    let diagnostics = ["a:before_fp_incomplete:AXChildren:-25204", "b:selection_lost"]
    switchResult.switch_diag = diagnostics
    check(encodedResult(switchResult)?["switch_diag"] as? [String] == diagnostics, "encode switch_diag array")

    let shared = String(repeating: "x", count: 100)
    let historyPrefix = Array(repeating: shared, count: 32)
    check(contentSignature([shared + "/project-a"]) != contentSignature([shared + "/project-b"]), "long task paths")
    check(contentSignature(historyPrefix + ["latest"]) != contentSignature(historyPrefix + ["older"]), "latest text")

    // F-05: Empty transition frame requires two consecutive matching empty samples or non-empty content.
    var emptyCount = 0
    var emptyStop: Bool? = nil
    check(shouldBreakOnContentChange(beforeEmpty: false, curEmpty: false, curHasStop: false,
                                     consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop),
          "F-05 non-empty to non-empty breaks immediately")
    check(shouldBreakOnContentChange(beforeEmpty: true, curEmpty: false, curHasStop: false,
                                     consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop),
          "F-05 empty to non-empty breaks immediately")
    check(!shouldBreakOnContentChange(beforeEmpty: false, curEmpty: true, curHasStop: false,
                                      consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop),
          "F-05 first empty transition frame does not break")
    check(!shouldBreakOnContentChange(beforeEmpty: false, curEmpty: true, curHasStop: true,
                                      consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop),
          "F-05 mismatched hasStop resets consecutive empty count")
    check(shouldBreakOnContentChange(beforeEmpty: false, curEmpty: true, curHasStop: true,
                                     consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop),
          "F-05 second matching empty frame breaks")
    emptyCount = 0
    emptyStop = nil
    check(!shouldBreakOnContentChange(beforeEmpty: false, curEmpty: true, curHasStop: false,
                                      consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop),
          "F-05 transient empty waits")
    check(shouldBreakOnContentChange(beforeEmpty: false, curEmpty: false, curHasStop: true,
                                     consecutiveEmpty: &emptyCount, lastEmptyHasStop: &emptyStop) && emptyCount == 0,
          "F-05 populated frame after transient empty breaks and resets")

    check(selectedConversationIDs([]) == nil, "F-35 empty items rejected")
}

private func testSidebarSnapshots(_ check: Check) {
    let dummy = AXUIElementCreateSystemWide()
    let fallback = (root: dummy, depth: 12)
    let visible = [dummy, dummy]
    let live = sidebarScanRoots(visibleRows: visible, fallback: fallback, readFailed: false, apiDisabled: false)
    check(live?.roots.count == visible.count && (live?.depth ?? fallback.depth) < fallback.depth,
          "prefer shallow visible rows over the full outline")
    for rows: [AXUIElement]? in [nil, [], visible] {
        if rows?.isEmpty != false {
            let scan = sidebarScanRoots(visibleRows: rows, fallback: fallback, readFailed: false, apiDisabled: false)
            check(scan?.roots.count == 1 && scan?.roots.first === dummy && scan?.depth == fallback.depth,
                  "absent or empty visible rows fall back to the scoped tree")
        }
        check(sidebarScanRoots(visibleRows: rows, fallback: fallback, readFailed: true, apiDisabled: false) == nil,
              "failed row probe cannot fall back or use partial rows")
        check(sidebarScanRoots(visibleRows: rows, fallback: fallback, readFailed: false, apiDisabled: true) == nil,
              "disabled AX cannot supply any scan roots")
    }

    let expected: Set<String> = ["a", "b", "c"]
    for transient in 0...2 {
        var windows = 0
        var reads = 0
        let snapshot = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { windows += 1; return $0 }) {
            _ -> Set<String>? in
            reads += 1
            if reads <= transient {
                _ = axReadSucceeded(reads == 1 ? .invalidUIElement : .cannotComplete, attribute: kAXRoleAttribute)
                return nil
            }
            return expected
        }
        check(snapshot?.state == expected && reads == transient + 1 && windows == reads,
              "fresh window and complete snapshot after \(transient) transient failures")
        check(lastAxReadFailureDetail == nil, "recovery discards earlier failure detail")
    }
    var attempts = 0
    let failed = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { $0 }) { _ -> Set<String>? in
        attempts += 1
        if attempts == 3 { return nil }
        _ = axReadSucceeded(.invalidUIElement, attribute: kAXRoleAttribute)
        return ["partial"]
    }
    check(failed == nil && attempts == 3 && lastAxReadFailureDetail == "AXRole:-25202",
          "reject partial snapshots and retain the last AX diagnostic after exhaustion")

    var windows = 0
    var reads = 0
    let missing = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { app in
        windows += 1
        if windows == 1 { _ = axReadSucceeded(.cannotComplete, attribute: kAXWindowsAttribute) }
        return app
    }) { _ -> [String]? in
        reads += 1
        return []
    }
    check(missing?.state.isEmpty == true && windows == 2 && reads == 1,
          "reject a tainted window, accept a clean missing conversation without retry")
}

private func testContentScope(_ check: Check) {
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let row = tree.node("AXButton", id: "sidebar.conversation.old", desc: "Folder")
    let outline = tree.node("AXOutline", [row])
    let other = tree.node("AXButton", id: "sidebar.conversation.other", desc: "New Chat")
    let sidebar = tree.node("AXGroup", [outline, other, tree.node("AXButton", desc: "Folders")])
    let content = tree.node("AXGroup", [tree.node("AXStaticText", desc: "message")])
    let split = tree.node("AXSplitGroup", [sidebar, tree.node("AXSplitter"), content])
    let newChat = tree.node("AXButton", desc: "New chat")
    let composer = tree.node("AXTextArea", desc: "Ask")
    let window = tree.node("AXWindow", [split, newChat, composer])
    var outlineReads = 0
    tree.onRead = { el, attr in
        if el === outline && attr == kAXChildrenAttribute { outlineReads += 1; return .invalidUIElement }
        return .success
    }
    check(!isInTaskMode(window) && findFolderButton(window) == nil, "V6-01 sidebar Folder is not a mode control")
    check(findNewChatButton(window) === newChat, "V6-01 ignore New Chat conversation outside the outline")
    check(findComposerTextArea(window) === composer, "V6-01 window fallback still finds the composer")
    let mode = tree.node("AXButton", id: "chat-input-mode-assign")
    let folder = tree.node("AXButton", desc: "文件夹")
    let remove = tree.node("AXButton")
    tree[remove, kAXHelpAttribute] = "Remove this selection" as NSString
    tree[content, kAXChildrenAttribute] = [mode, folder, remove] as NSArray
    check(findTaskModeButton(window) === mode && findFolderButton(window) === folder, "V6-01 find content controls")
    check(!folderSelectionCleared(window), "V6-05 coexisting folder button cannot prove removal")
    tree[content, kAXChildrenAttribute] = [folder] as NSArray
    check(folderSelectionCleared(window), "V6-05 clean folder selector")
    let before = contentPaneFingerprint(window)
    check(before?.contentScoped == true, "V6-03 content scope recorded")
    tree[window, kAXChildrenAttribute] = [outline, row, tree.node("AXStaticText", desc: "toolbar")] as NSArray
    check(findFolderButton(window) == nil && findTaskModeButton(window) == nil, "V6-01 no split group fallback")
    let fallback = contentPaneFingerprint(window)
    check(fallback?.contentScoped == false && contentPaneFingerprint(window, matching: before) == nil,
          "V6-03 window fallback never establishes a pane change")
    tree[window, kAXChildrenAttribute] = [split] as NSArray
    check(contentPaneFingerprint(window, matching: fallback) == nil, "V6-03 reverse scope mismatch")
    check(outlineReads == 0, "V6-01 never traverse AXOutline for controls or fingerprints")
    tree.onRead = { el, attr in el === split && attr == kAXChildrenAttribute ? .invalidUIElement : .success }
    check(contentPaneFingerprint(window) == nil, "V6-03 failed scope probe cannot fall back to window text")
    check(!folderSelectionCleared(window), "V6-05 incomplete chip scan cannot confirm removal")

    // Single-pass isInTaskMode preserves windowDepth 15 for controls vs 20 for composer (depth 11 vs 16 in content).
    tree.onRead = nil
    func nest(_ leaf: AXUIElement, depth: Int) -> AXUIElement {
        var cur = leaf
        for _ in 0..<depth { cur = tree.node("AXGroup", [cur]) }
        return cur
    }
    let deepFolder = nest(tree.node("AXButton", desc: "文件夹"), depth: 11) // depth 12 under content (> 11)
    let deepComposer = nest(tree.node("AXTextArea", desc: "Assign a task"), depth: 11) // depth 12 under content (<= 16)
    tree[content, kAXChildrenAttribute] = [deepFolder] as NSArray
    tree[window, kAXChildrenAttribute] = [split] as NSArray
    check(!isInTaskMode(window), "isInTaskMode respects control depth 15 (11 in content)")
    tree[content, kAXChildrenAttribute] = [deepComposer] as NSArray
    check(isInTaskMode(window), "isInTaskMode preserves composer depth 20 (16 in content)")
    let chatModeBtn = tree.node("AXButton", id: "chat-input-mode-assign")
    tree[chatModeBtn, kAXHelpAttribute] = "Switch to chat" as NSString
    tree[content, kAXChildrenAttribute] = [chatModeBtn] as NSArray
    check(isInTaskMode(window), "isInTaskMode detects switch-to-chat mode button")
    let plainArea = tree.node("AXTextArea", desc: "Notes")
    let preferredChatArea = tree.node("AXTextArea", desc: "Ask")
    let preferredTaskArea = tree.node("AXTextArea", desc: "Assign a task")
    tree[content, kAXChildrenAttribute] = [preferredChatArea, preferredTaskArea] as NSArray
    check(!isInTaskMode(window), "isInTaskMode uses first preferred composer")
    tree[content, kAXChildrenAttribute] = [plainArea, preferredTaskArea] as NSArray
    check(isInTaskMode(window), "isInTaskMode skips non-preferred AXTextArea to match preferred composer")
    let windowTaskComposer = tree.node("AXTextArea", desc: "Assign a task")
    tree[content, kAXChildrenAttribute] = [plainArea] as NSArray
    tree[window, kAXChildrenAttribute] = [split, windowTaskComposer] as NSArray
    check(!isInTaskMode(window), "isInTaskMode does not fall back to window when content has fallback AXTextArea")
    tree[content, kAXChildrenAttribute] = [tree.node("AXStaticText", desc: "empty")] as NSArray
    check(isInTaskMode(window), "isInTaskMode preserves window composer fallback when content has no AXTextArea")
}

private func testFolderMenuPress(_ check: Check) {
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let item = tree.node("AXMenuItem")
    let menu = tree.node("AXMenu", [item])
    for press in [AXError.success, .failure, .cannotComplete] {
        for chip in [false, true] {
            var events: [String] = []
            tree.perform = { el, action in
                if el === item && action == kAXPressAction { events.append("press"); return press }
                if el === menu && action == kAXCancelAction { events.append("cancel"); return .success }
                return .actionUnsupported
            }
            let error = selectFolderMenuItem(item, menu: menu, mount: "project") {
                events.append("verify")
                return chip
            }
            if press == .cannotComplete {
                check(error != nil && events == ["press", "cancel"], "V7-08 reject hard menu errors")
            } else {
                check((error == nil) == chip && events == (chip ? ["press", "verify"] : ["press", "verify", "cancel"]),
                      "V7-08 exact chip required after \(press.rawValue)")
            }
        }
    }
}

private func testSidebarVisibility(_ check: Check) {
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let id = "sidebar.conversation.current"
    let stale = tree.node("AXButton", id: id)
    let current = tree.node("AXButton", id: id)
    tree[current, kAXSelectedAttribute] = true as NSNumber
    let outline = tree.node("AXOutline")
    tree[outline, kAXVisibleRowsAttribute] = [current] as NSArray
    let bar = tree.node("AXScrollBar")
    tree[bar, kAXOrientationAttribute] = "AXVerticalOrientation" as NSString
    let area = tree.node("AXScrollArea", [outline, bar])
    let sidebar = tree.node("AXGroup", [area])
    let toggle = tree.node("AXButton", id: "sidebar_toggle")
    let content = tree.node("AXGroup", [tree.node("AXButton", id: "stop_button")])
    let split = tree.node("AXSplitGroup", [sidebar, content])
    let window = tree.node("AXWindow", [split, toggle])
    var presses = 0
    var staleReads = 0
    var outlineReads = 0
    var transient = 1
    tree.perform = { _, _ in presses += 1; return .actionUnsupported }
    tree.onRead = { el, attr in
        if el === stale { staleReads += 1; return .invalidUIElement }
        if el === outline && attr == kAXChildrenAttribute { outlineReads += 1; return .invalidUIElement }
        if el === outline && attr == kAXVisibleRowsAttribute && transient > 0 {
            transient -= 1
            return .cannotComplete
        }
        return .success
    }
    let item = SidebarConvItem(id: id, desc: "chat", element: stale, selected: false)
    let selected = selectConversationDetailed(tree.app, item: item)
    check(selected.window === window && staleReads == 0 && presses == 0 && transient == 0,
          "V6-02 a retried inline selection skips pressing the recycled row and settling an active pane")
    check(sidebarVisibility(window) == .visible, "F-35 a live row confirms visibility")
    check(findSidebarVerticalScrollBar(window) === bar, "V6-07 locate vertical scrollbar next to outline")
    tree[area, kAXChildrenAttribute] = [outline] as NSArray
    check(findSidebarVerticalScrollBar(window) == nil && outlineReads == 0, "V6-07 absent scrollbar skips rows")
    transient = 1
    check(ensureSidebarVisible(tree.app) && presses == 0, "V6-06 transient read never toggles an open sidebar")
    transient = 4
    check(sidebarVisibility(window) == .unreadable && !ensureSidebarVisible(tree.app) && presses == 0,
          "V6-06 bounded failure cannot press a stateful toggle")
    tree[outline, kAXVisibleRowsAttribute] = [] as NSArray
    check(sidebarVisibility(window) == .visible, "F-35 empty open outline")
    tree[area, kAXChildrenAttribute] = [] as NSArray
    check(sidebarVisibility(window) == .visible, "F-35 expanded empty sidebar pane")
    tree[area, kAXChildrenAttribute] = [outline] as NSArray
    var point = CGPoint.zero
    var size = CGSize(width: 1, height: 100)
    for el in [sidebar, outline] {
        tree[el, kAXPositionAttribute] = AXValueCreate(.cgPoint, &point)
        tree[el, kAXSizeAttribute] = AXValueCreate(.cgSize, &size)
    }
    check(sidebarVisibility(window) == .collapsed, "F-35 narrow outline and pane are collapsed")
    tree.perform = { [unowned tree] el, action in
        guard el === toggle && action == kAXPressAction else { return .actionUnsupported }
        presses += 1
        tree[outline, kAXSizeAttribute] = nil
        return .failure
    }
    check(ensureSidebarVisible(tree.app) && presses == 1 && outlineReads == 0,
          "V6-06 only toggle a cleanly collapsed sidebar, without reading hidden rows")
}

private func testSidebarCoverage(_ check: Check) {
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let outline = tree.node("AXOutline")
    let area = tree.node("AXScrollArea", [outline])
    let window = tree.node("AXWindow", [area])
    let bar = tree.node("AXScrollBar")
    let item = SidebarConvItem(id: "sidebar.conversation.hidden", desc: "", element: tree.node("AXButton"))
    func search() -> SidebarScrollSearchResult {
        findSidebarConversationWithScroll(tree.app) { $0.first }
    }
    check(search().complete, "V6-04 visible empty sidebar without scrollbar")
    let missing = conversationStatus(tree.app, item: item, tools: [])
    check(missing.ok && missing.conv_found == false, "V7-06 no scrollbar confirms missing row")
    tree[area, kAXVerticalScrollBarAttribute] = bar
    tree[bar, kAXValueAttribute] = 0 as NSNumber
    check(search().complete, "V6-04 visible empty sidebar with scrollbar at zero")
    var shifted = conversationStatus(tree.app, item: item, tools: [])
    check(!shifted.ok && shifted.code == 14, "V7-06 viewport shift is an incomplete snapshot")
    shifted.tool_allowed = "list_tasks"
    let postClick = finalizedStatus(shifted, apiDisabled: false)
    check(postClick.ok && postClick.tool_allowed == "list_tasks" && postClick.conv_found == nil &&
          postClick.in_progress == nil, "V7-06 viewport shift cannot report missing or idle after approval")
    tree[bar, kAXValueAttribute] = 0.6 as NSNumber
    let top = search()
    check(top.complete && top.scrolled && top.scrollBefore == 0.6 && readSidebarScrollPos(window) == 0,
          "V6-04 return to the top before confirming an empty sidebar")

    // Converging scrollToTop handles virtualized sidebar bounce & sub-pixel epsilon cleanly.
    check(isSidebarAtTop(0.0) && isSidebarAtTop(0.004) && !isSidebarAtTop(0.01) && !isSidebarAtTop(nil),
          "sidebar top epsilon accepts near-zero and rejects non-top/nil")
    let alreadyTop = convergeSidebarToTop(initialPos: 0.002, hasScrollBar: { true }, setTop: { false }, readPos: { 0.002 })
    check(alreadyTop.ok && !alreadyTop.scrolled, "convergeSidebarToTop skips scroll when already within top epsilon")
    var bounceSeq: [Double?] = [0.12, 0.03, 0.001]
    var setCount = 0
    let bounced = convergeSidebarToTop(
        initialPos: 1.0,
        hasScrollBar: { true },
        setTop: { setCount += 1; return true },
        readPos: { bounceSeq.isEmpty ? 0.0 : bounceSeq.removeFirst() },
        maxAttempts: 5
    )
    check(bounced.ok && bounced.scrolled && setCount == 3 && bounced.detail == nil,
          "convergeSidebarToTop retries through virtualized height bounce until top")
    let stuck = convergeSidebarToTop(
        initialPos: 1.0,
        hasScrollBar: { true },
        setTop: { true },
        readPos: { 0.25 },
        maxAttempts: 2
    )
    check(!stuck.ok && stuck.scrolled && stuck.detail == "pos=0.2500",
          "convergeSidebarToTop reports exact stuck scroll position on failure")
    let setFailed = convergeSidebarToTop(
        initialPos: 0.8,
        hasScrollBar: { true },
        setTop: { false },
        readPos: { 0.8 },
        maxAttempts: 3
    )
    check(!setFailed.ok && !setFailed.scrolled && setFailed.detail == "set_top_failed@1",
          "convergeSidebarToTop reports set_top_failed with attempt number")
    let barGone = convergeSidebarToTop(
        initialPos: 0.5,
        hasScrollBar: { false },
        setTop: { true },
        readPos: { nil },
        maxAttempts: 2
    )
    check(barGone.ok && barGone.scrolled, "convergeSidebarToTop succeeds if scrollbar disappears after jumping to top")
    let nilWithBar = convergeSidebarToTop(
        initialPos: nil,
        hasScrollBar: { true },
        setTop: { true },
        readPos: { nil }
    )
    check(!nilWithBar.ok && nilWithBar.detail == "scroll_pos_nil_with_bar",
          "convergeSidebarToTop fails when scroll position is nil while scrollbar exists")
    tree[bar, kAXValueAttribute] = 0.4 as NSNumber
    tree[item.element, kAXIdentifierAttribute] = item.id as NSString
    tree.onRead = { [unowned tree] el, attr in
        if el === outline, attr == kAXVisibleRowsAttribute, tree[bar, kAXValueAttribute] as? Double == 0 {
            tree[outline, kAXVisibleRowsAttribute] = [item.element] as NSArray
        }
        return .success
    }
    var scrollActions = 0
    tree.perform = { el, action in
        if el === item.element && action == "AXScrollToVisible" { scrollActions += 1 }
        return .success
    }
    check(search().item?.id == item.id && scrollActions == 1, "V6-04/V6-08 reacquire a row at the top")
    tree[outline, kAXVisibleRowsAttribute] = nil
    tree.onRead = { el, attr in el === area && attr == kAXVerticalScrollBarAttribute ? .cannotComplete : .success }
    check(conversationStatus(tree.app, item: item, tools: []).code == 14, "V7-06 failed scrollbar probe")
    tree.onRead = nil
    tree[window, kAXChildrenAttribute] = [] as NSArray
    check(!search().complete, "V6-04 hidden sidebar cannot prove an empty account")
    let options = Options(["conv-status", "--conv-id", item.id])
    let status = runConversationCommand(tree.app, window: window, options: options, mount: "")
    check(!status.ok && status.code == 14, "V7-05 missing sidebar toggle is a scan failure")

    // F-34: Malformed --conv-id without sidebar.conversation. prefix short-circuits immediately without scanning/scrolling.
    tree[window, kAXChildrenAttribute] = [area] as NSArray
    tree[area, kAXVerticalScrollBarAttribute] = bar
    tree[bar, kAXValueAttribute] = 0.5 as NSNumber
    var malformedReads = 0
    tree.onRead = { _, _ in malformedReads += 1; return .success }
    let malformedStatus = runConversationCommand(
        tree.app, window: window, options: Options(["conv-status", "--conv-id", "malformed"]), mount: ""
    )
    check(malformedStatus.ok && malformedStatus.code == 0 && malformedStatus.conv_found == false &&
          malformedStatus.conv_id == "malformed" && malformedReads == 0,
          "F-34 conv-status short-circuits malformed conv-id without AX reads or scroll")
    let malformedStop = runConversationCommand(
        tree.app, window: window, options: Options(["stop-conv", "--conv-id", "malformed"]), mount: ""
    )
    check(!malformedStop.ok && malformedStop.code == 13 && malformedStop.conv_found == false &&
          malformedStop.conv_id == "malformed" && malformedReads == 0,
          "F-34 stop-conv short-circuits malformed conv-id with code 13 without AX reads or scroll")
    tree.onRead = nil
}

private func testDisabledSidebar(_ check: Check) {
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let area = tree.node("AXScrollArea", [tree.node("AXOutline")])
    let dummy = tree.node("AXWindow", [area])
    tree[area, kAXVerticalScrollBarAttribute] = tree.node("AXScrollBar")
    tree.setError = .apiDisabled
    var reads = 0
    let snapshot = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { $0 }) { _ -> [String]? in
        reads += 1
        check(!setSidebarScrollPos(dummy, value: 0) && axApiDisabled, "V6-08 scroll disables AX immediately")
        return nil
    }
    check(snapshot == nil && reads == 1, "disabled AX immediately stops snapshot retries")
    let disabled = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { $0 }) { _ -> [String]? in
        reads += 1
        return ["stale"]
    }
    check(disabled == nil && reads == 1, "never start a read when AX is already disabled")
    check(sidebarVisibility(dummy) == .unreadable, "F-35 disabled AX cannot confirm an open sidebar")
    let item = SidebarConvItem(id: "sidebar.conversation.disabled", desc: "", element: dummy)
    let options = Options(["conv-status", "--conv-id", item.id])
    let status = JSONResult(ok: true, code: 0, conv_id: item.id)
    check(stopConversation(tree.app, item: item).code == 10, "V7-07 disabled stop")
    check(continueConversation(tree.app, item: item, options: options, mount: "").code == 10, "V7-07 disabled continue")
    check(sendPrompt(tree.app, options: options, result: status).code == 10, "V7-07 disabled before send")
    check(submissionFailure(status, "MAYBE_SENT").error == "MAYBE_SENT", "V7-07 post-press marker survives")
    let card = PendingCard(name: "list_tasks", canonical: "list_tasks", excerpt: "Run list_tasks?",
                           button: ConfirmationNode(role: "AXButton", kind: .allow, enabled: true, element: dummy))
    for error in [AXError.failure, .cannotComplete] {
        let failed = failedToolPressStatus(status, tool: card.name, error: error, original: card,
                                           fresh: axScanFailure(status), afterCards: [])
        let result = finalizedStatus(failed, apiDisabled: true)
        check(!result.ok && result.code == 10 && result.tool_allowed == nil && result.ambiguous == true &&
              result.error?.hasPrefix("MAYBE_ALLOWED:") == true, "V7-04 disabled AX preserves uncertain approval")
    }
    // F-01 & F-02 & F-33: Disabled AX fails closed in toolCardDismissed, root axAttr, and dumpWindowAX.
    check(!toolCardDismissed(card, after: []), "F-01 toolCardDismissed fails closed when axApiDisabled")
    check(axAttr(tree.app, kAXWindowsAttribute, geminiRoot: true, rootRetryDelayUs: 0) == nil && axApiDisabled,
          "F-02 geminiRoot returns nil once axApiDisabled is latched")
    let disabledDump = dumpWindowAX(dummy)
    check(!disabledDump.ok && disabledDump.code == 10 && disabledDump.dump != nil,
          "F-33 dumpWindowAX reports code 10 when axApiDisabled")
}

private func testBadgeParsing(_ check: Check) {
    // Sidebar badge suffix parsing (P1 #8).
    for (desc, busy, attn) in [
        ("Fix running tests", false, false),
        ("Fix running tests, Ready", false, false),
        ("Fix running tests, In progress", true, false),
        ("Fix running tests, In progress, Pinned", true, false),
        ("Fix running tests, Needs attention, On this Mac, Pinned", false, true),
        ("“修复正在运行的测试”，准备就绪", false, false),
        ("“修复正在运行的测试”，进行中", true, false),
        ("“任务”，需要注意，已置顶", false, true),
        ("“任务”，进行中，在此 Mac 上", true, false),
        ("Debug, needs attention, later, Ready", false, false),
        ("Debug, in progress, notes", false, false),
        ("正在运行的脚本", false, false),
    ] {
        check(isSidebarItemBusy(desc) == busy && isSidebarItemNeedsAttention(desc) == attn, "sidebar \(desc)")
    }
}

private func testScrollAndBisection(_ check: Check) {
    let dummy = AXUIElementCreateSystemWide()
    for total in [12, 46, 160, 321, 900] {
        var seen: Set<String> = []
        var positions: [Double] = []
        var middleReads = 0
        let complete = scanSidebarPositions { position in
            positions.append(position)
            let sample = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { $0 }) { _ -> Set<String>? in
                if position == 0.5 {
                    middleReads += 1
                    if middleReads <= 2 {
                        _ = axReadSucceeded(.invalidUIElement, attribute: kAXRoleAttribute)
                        return nil
                    }
                }
                let first = Int(position * Double(total - 12))
                return Set((first..<(first + 12)).map(String.init))
            }
            guard let visible = sample?.state else { return nil }
            seen.formUnion(visible)
            return visible
        }
        check(middleReads == 3 && positions.filter { $0 == 0.5 }.count == 1,
              "recover two stale reads without repeating the scroll for \(total) rows")
        check(complete && positions.first == 0 && positions.last == 1, "cover both ends of \(total) rows")
        check(seen == Set((0..<total).map(String.init)), "no gaps in \(total) rows")
        check(positions.count <= kSidebarMaxScrollSteps, "bounded scan \(total)")
        if total >= 160 {
            check(positions.count > 2 && positions[2] == positions[1] / 2, "bisect a disjoint interval \(total)")
        }
    }
    var visits = 0
    let disjoint = scanSidebarPositions { _ in
        visits += 1
        return ["row-\(visits)"]
    }
    check(!disjoint && visits == kSidebarMaxScrollSteps, "unstable rows cannot loop or claim full coverage")
    check(!scanSidebarPositions { _ in [] }, "empty viewport cannot prove overlap")
    check(!scanSidebarPositions { position in position == 0 ? ["a"] : nil }, "abort on missing sample")

    var scrolls = 0
    var reads = 0
    let incomplete = scanSidebarPositions { position in
        if position == 0 { return ["a"] }
        scrolls += 1
        let sample = readSidebarWithRetry(dummy, retryDelayUs: 0, getWindow: { $0 }) { _ -> Set<String>? in
            reads += 1
            _ = axReadSucceeded(.cannotComplete, attribute: kAXVisibleRowsAttribute)
            return nil
        }
        return sample?.state
    }
    check(!incomplete && scrolls == 1 && reads == 3 && lastAxReadFailureDetail == "AXVisibleRows:-25204",
          "persistent mid-scroll failures abort coverage without advancing")

    // F-09: Full-sidebar enumeration finds off-screen selected conversation and prevents mis-binding as fresh.
    var allIDs: Set<String> = []
    var allSelected: Set<String> = []
    let offscreenSelected = "180"
    let fullCovered = scanSidebarPositions { position in
        let first = Int(position * Double(200 - 12))
        let visible = Set((first..<(first + 12)).map(String.init))
        allIDs.formUnion(visible)
        if visible.contains(offscreenSelected) {
            allSelected.insert(offscreenSelected)
        }
        return visible
    }
    check(fullCovered && allIDs.count == 200 && allSelected == [offscreenSelected],
          "F-09 full scan finds off-screen selected row")
    check(!newTaskTransitioned(priorIDs: allIDs, selected: [], before: ["old pane"], current: ["old pane"],
                               hasStop: false, requireContentChange: !allSelected.isEmpty),
          "F-09 off-screen selection forces content change")
    check(newSelectedConversation(before: allIDs, selected: [offscreenSelected]) == nil,
          "F-09 off-screen pre-existing row cannot bind as fresh")
}

private func testMountRoots(_ check: Check) {
    for path in ["/", "/Users", "/Volumes", "/tmp", "/private/tmp", "relative"] {
        check(!isAllowedMountRoot(path), "reject mount root \(path)")
    }
    let base = canonicalPath(FileManager.default.currentDirectoryPath)
    let mount = base + "/a/work"
    check(isAllowedMountRoot(mount), "allow project root")
    check(findBestConnectedRoot(targetCanonical: mount + "/sub", roots: [mount, base]) == mount, "deepest mount")
    check(findBestConnectedRoot(targetCanonical: mount + "-other", roots: [mount]) == nil, "mount boundary")

    // F-16 & F-36: Case-insensitive + trailing-slash broad root checks including /System/Volumes/Data/* firmlink roots.
    for path in [
        "/users", "/USERS/", "/Users//", "/volumes/", "/VOLUMES", "/TMP/", "/PRIVATE/TMP/", "///",
        "/System/Volumes/Data", "/System/Volumes/Data/", "/system/volumes/data/users",
        "/System/Volumes/Data/Users/", "/System/Volumes/Data/Volumes",
        "/System/Volumes/Data/private/tmp", "/SYSTEM/VOLUMES/DATA/PRIVATE/TMP/",
    ] {
        check(!isAllowedMountRoot(path), "F-16/F-36 reject broad mount root \(path)")
    }
    check(isAllowedMountRoot("/System/Volumes/Data/Users/alice/project"), "F-36 allow nested project under Data volume")
    let tmpBase = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("ax-helper-f16-\(UUID().uuidString)")
    let realDir = tmpBase.appendingPathComponent("real")
    let nestedReal = realDir.appendingPathComponent("sub")
    let symDir = tmpBase.appendingPathComponent("sym")
    let ancestorLink = tmpBase.appendingPathComponent("ancestor-link")
    let regFile = tmpBase.appendingPathComponent("file")
    let f16DirCreated = (try? FileManager.default.createDirectory(at: nestedReal, withIntermediateDirectories: true)) != nil
    defer { try? FileManager.default.removeItem(at: tmpBase) }
    if f16DirCreated {
        _ = try? FileManager.default.createSymbolicLink(at: symDir, withDestinationURL: realDir)
        _ = try? FileManager.default.createSymbolicLink(at: ancestorLink, withDestinationURL: realDir)
        _ = try? Data("x".utf8).write(to: regFile)
    }
    check(f16DirCreated && isUnaliasedExistingDirectory(realDir.path), "F-16 accept real dir")
    check(f16DirCreated && !isUnaliasedExistingDirectory(symDir.path), "F-16 reject symlinked dir")
    check(f16DirCreated && !isUnaliasedExistingDirectory(symDir.path + "/"), "F-16 reject trailing-slash symlinked dir")
    check(f16DirCreated && !isUnaliasedExistingDirectory(ancestorLink.appendingPathComponent("sub").path),
          "F-16 reject symlinked ancestor dir")
    check(f16DirCreated && !isUnaliasedExistingDirectory(regFile.path), "F-16 reject regular file")
    check(!isUnaliasedExistingDirectory(tmpBase.appendingPathComponent("missing").path), "F-16 reject missing dir")

    // F-14: canonicalPath resolves the deepest existing ancestor when the leaf does not exist yet.
    let missingVar = "/var/ax-helper-f14-missing-\(UUID().uuidString)/nested/leaf"
    let canonVar = canonicalPath(missingVar)
    check(canonVar == "/private" + missingVar, "F-14 non-existent child under /var resolves /var -> /private/var")
    check(canonicalPath("/var/tmp/ax-helper-f14-missing/../child") == "/private/var/tmp/child",
          "F-14 non-existent path with .. standardizes suffix cleanly")
    if f16DirCreated {
        let realCanon = canonicalPath(realDir.path)
        check(canonicalPath(symDir.path + "/future/child") == realCanon + "/future/child",
              "F-14 non-existent child under symlinked ancestor resolves ancestor")
        let mixedDir = tmpBase.appendingPathComponent("MixedCaseParent")
        let mixedCreated = (try? FileManager.default.createDirectory(at: mixedDir, withIntermediateDirectories: true)) != nil
        if mixedCreated {
            let mixedCanon = canonicalPath(mixedDir.path)
            let lowerVariant = tmpBase.appendingPathComponent("mixedcaseparent").path
            if let resolvedLower = realpath(lowerVariant, nil) {
                defer { free(resolvedLower) }
                if String(cString: resolvedLower) == mixedCanon {
                    check(canonicalPath(lowerVariant + "/future/leaf") == mixedCanon + "/future/leaf",
                          "F-14 APFS case-variant parent canonicalizes before appending non-existent suffix")
                }
            }
        }
    }
}

private func testDuplicateBasenameGuard(_ check: Check) {
    let mount = "/a/work"
    check(hasUniqueFolderBasename(mount: mount, roots: [mount, "/b/workspace"]), "unique chip")
    check(hasUniqueFolderBasename(mount: mount, roots: [mount, mount]), "duplicate bookmark for same root")
    check(!hasUniqueFolderBasename(mount: mount, roots: [mount, "/b/work"]), "ambiguous basename")
    check(!hasUniqueFolderBasename(mount: mount, roots: ["/b/work"]), "authorization changed")
    check(!hasUniqueFolderBasename(mount: mount, roots: []), "unreadable roots")

    // F-32: hasExactFolderChip accepts pre-resolved roots to avoid repeated plist/lstat I/O in polling loops.
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let removeBtn = tree.node("AXButton")
    tree[removeBtn, kAXHelpAttribute] = "Remove this selection" as NSString
    let chipBtn = tree.node("AXButton", desc: "work")
    tree[chipBtn, kAXHelpAttribute] = "work" as NSString
    let content = tree.node("AXGroup", [removeBtn, chipBtn])
    let split = tree.node("AXSplitGroup", [tree.node("AXGroup", [tree.node("AXOutline")]), content])
    let window = tree.node("AXWindow", [split])
    check(hasExactFolderChip(window, mount: mount, roots: [mount, "/b/workspace"]) == true,
          "F-32 pre-resolved roots verify exact folder chip without disk I/O")
    check(hasExactFolderChip(window, mount: mount, roots: [mount, "/b/work"]) == false,
          "F-32 pre-resolved duplicate basename fails closed")
    check(hasExactFolderChip(window, mount: mount, roots: []) == false,
          "F-32 empty pre-resolved roots fails closed")
}

private func testAccountConfig(_ check: Check) {
    // Account config protobuf parsing fail-closed checks (P2 #8.15).
    check(parseActiveUserAliasFromAccountConfigData(Data([0x22, 0x06]) + Data("second".utf8)) == "second", "valid account_config")
    check(parseActiveUserAliasFromAccountConfigData(Data([0x22, 0x00])) == nil, "empty field 4")
    check(parseActiveUserAliasFromAccountConfigData(Data()) == nil, "empty account_config")
    check(parseActiveUserAliasFromAccountConfigData(Data([0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])) == nil, "corrupt account_config")
}

private func testModelSelection(_ check: Check) {
    // F-47: Unreadable current model fails fast when target model is specified.
    check(modelSelectionPreflight(currentModel: nil, targetModel: "Pro") == .unreadable, "F-47 nil current model fails fast")
    check(modelSelectionPreflight(currentModel: "  ", targetModel: "Pro") == .unreadable, "F-47 blank current model fails fast")
    check(modelSelectionPreflight(currentModel: nil, targetModel: "") == .keepCurrent(""), "F-47 empty target keeps unreadable")
    check(modelSelectionPreflight(currentModel: "Pro", targetModel: "pro") == .keepCurrent("Pro"), "F-47 matching model keeps current")
    check(modelSelectionPreflight(currentModel: "Flash", targetModel: "Pro") == .cycleFrom("Flash"), "F-47 mismatched model cycles")

    // EN & ZH model selector label parsing (P2 #8.9).
    for (raw, expected) in [
        ("Pro, Choose model", "Pro"),
        ("Flash, choose model", "Flash"),
        ("Thinking, Select model", "Thinking"),
        ("Pro，选择模型", "Pro"),
        ("Ultra", "Ultra"),
        // F-15: Generic prompt-only labels must parse to empty so later attributes are checked.
        ("Choose model", ""),
        ("choose model", ""),
        ("Select model", ""),
        ("选择模型", ""),
        ("  Choose model  ", ""),
        ("，选择模型", ""),
        (", Select model", ""),
    ] {
        check(parseModelNameFromLabel(raw) == expected, "model \(raw)")
    }

    // F-15: parseModelNameFromSelector falls through generic description to title/value.
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let btn1 = tree.node("AXButton", desc: "Choose model")
    tree[btn1, kAXTitleAttribute] = "Pro" as NSString
    check(parseModelNameFromSelector(btn1) == "Pro", "F-15 generic description falls through to AXTitle")
    let btn2 = tree.node("AXButton", desc: "选择模型")
    tree[btn2, kAXTitleAttribute] = "" as NSString
    tree[btn2, kAXValueAttribute] = "Flash" as NSString
    check(parseModelNameFromSelector(btn2) == "Flash", "F-15 generic zh description falls through to AXValue")
    let btn3 = tree.node("AXButton", desc: "Select model")
    tree[btn3, kAXTitleAttribute] = "选择模型" as NSString
    tree[btn3, kAXValueAttribute] = "" as NSString
    check(parseModelNameFromSelector(btn3) == "", "F-15 all-generic selector attributes return empty")
    let btn4 = tree.node("AXButton", desc: "Thinking, Choose model")
    tree[btn4, kAXTitleAttribute] = "Fallback" as NSString
    check(parseModelNameFromSelector(btn4) == "Thinking", "F-15 valid description takes precedence")
}

private func testNewTaskTransition(_ check: Check) {
    let before: Set<String> = ["old", "pinned"]
    func ready(_ selected: Set<String>, _ texts: [String], stop: Bool? = false) -> Bool {
        newTaskTransitioned(priorIDs: before, selected: selected, before: ["old message"],
                            current: texts, hasStop: stop)
    }
    check(!freshPaneIsIdle(priorIDs: before, selected: ["old"], hasStop: false), "reselected old chat before send")
    check(!freshPaneIsIdle(priorIDs: before, selected: ["one", "two"], hasStop: false), "ambiguous active pane")
    check(!freshPaneIsIdle(priorIDs: before, selected: [], hasStop: nil), "pre-send stop scan incomplete")
    check(!ready(["old"], ["old message"]), "old task mode at zero milliseconds")
    check(!ready(["old"], []), "content emptied ahead of selection")
    check(!ready(["pinned"], ["welcome"]), "different pre-existing row selected")
    check(!ready([], ["old message"]), "selection cleared ahead of pane")
    check(!ready([], [], stop: true), "running pane")
    check(!ready([], [], stop: nil), "incomplete stop scan")
    check(ready([], []), "empty new pane")
    check(ready([], ["welcome"]), "new welcome pane")
    let greeting = ["How can I help?"]
    check(newTaskTransitioned(priorIDs: before, selected: [], before: greeting, current: greeting,
                              hasStop: false, requireContentChange: false), "unchanged idle welcome screen")
    check(!newTaskTransitioned(priorIDs: before, selected: [], before: greeting, current: greeting,
                               hasStop: false, requireContentChange: true), "unchanged existing pane must wait")
    check(ready(["new"], ["welcome"]), "newly selected chat")
    check(newSelectedConversation(before: before, selected: []) == nil, "unselected singleton cannot bind")
    check(newSelectedConversation(before: before, selected: ["old"]) == nil, "old selection cannot bind")
    check(newSelectedConversation(before: before, selected: ["old", "new"]) == nil, "ambiguous selection")
    check(newSelectedConversation(before: before, selected: ["new"]) == "new", "selected new row binds")

    // F-10: Stage diagnostics for newTaskTransitionFailureReason.
    check(newTaskTransitionFailureReason(priorIDs: before, selected: [], before: ["old"], current: [],
                                         hasStop: false, requireContentChange: true) == nil, "F-10 transitioned")
    check(newTaskTransitionFailureReason(priorIDs: before, selected: [], before: ["old"], current: [],
                                         hasStop: true, requireContentChange: true) == "pane_busy", "F-10 pane_busy")
    check(newTaskTransitionFailureReason(priorIDs: before, selected: [], before: ["old"], current: [],
                                         hasStop: nil, requireContentChange: true) == "stop_scan_incomplete", "F-10 stop_scan")
    check(newTaskTransitionFailureReason(priorIDs: before, selected: ["a", "b"], before: ["old"], current: [],
                                         hasStop: false, requireContentChange: true) == "ambiguous_selection", "F-10 ambiguous")
    check(newTaskTransitionFailureReason(priorIDs: before, selected: ["old"], before: ["old"], current: [],
                                         hasStop: false, requireContentChange: true) == "prior_still_selected", "F-10 prior_selected")
    check(newTaskTransitionFailureReason(priorIDs: before, selected: [], before: ["old"], current: ["old"],
                                         hasStop: false, requireContentChange: true) == "content_unchanged", "F-10 unchanged")

    // F-10: taskBtn SwiftUI -25200 must still allow waitUntil verification even if Switch to Task menu is disabled or errors.
    check(shouldWaitForTaskModeSwitch(taskBtnPress: .success, taskBtnVerified: false, menuItemEnabled: nil, menuItemPress: nil),
          "F-10 taskBtn success")
    check(shouldWaitForTaskModeSwitch(taskBtnPress: .failure, taskBtnVerified: true, menuItemEnabled: nil, menuItemPress: nil),
          "F-10 taskBtn -25200 verified")
    check(shouldWaitForTaskModeSwitch(taskBtnPress: .failure, taskBtnVerified: false, menuItemEnabled: false, menuItemPress: nil),
          "F-10 taskBtn -25200 with disabled menu still verifies")
    check(shouldWaitForTaskModeSwitch(taskBtnPress: .failure, taskBtnVerified: false, menuItemEnabled: true, menuItemPress: .cannotComplete),
          "F-10 taskBtn -25200 with menu error still verifies")
    check(shouldWaitForTaskModeSwitch(taskBtnPress: .failure, taskBtnVerified: false, menuItemEnabled: nil, menuItemPress: nil),
          "F-10 taskBtn -25200 with missing menu still verifies")
    check(shouldWaitForTaskModeSwitch(taskBtnPress: .actionUnsupported, taskBtnVerified: false, menuItemEnabled: true, menuItemPress: .success),
          "F-10 menu fallback succeeds after taskBtn failure")
    check(!shouldWaitForTaskModeSwitch(taskBtnPress: .actionUnsupported, taskBtnVerified: false, menuItemEnabled: false, menuItemPress: nil),
          "F-10 non-tolerated taskBtn + disabled menu fails trigger")
    check(!shouldWaitForTaskModeSwitch(taskBtnPress: .actionUnsupported, taskBtnVerified: false, menuItemEnabled: true, menuItemPress: .cannotComplete),
          "F-10 non-tolerated taskBtn + menu error fails trigger")
    check(!shouldWaitForTaskModeSwitch(taskBtnPress: nil, taskBtnVerified: false, menuItemEnabled: nil, menuItemPress: nil),
          "F-10 missing both taskBtn and menu fails trigger")
}

private func testSubmission(_ check: Check) {
    check(submissionState(hasStop: true, draft: "prompt", prompt: "prompt") == .submitted, "stop after press")
    check(submissionState(hasStop: false, draft: "", prompt: "prompt") == .submitted, "cleared after press")
    check(submissionState(hasStop: false, draft: "prompt", prompt: "prompt") == .unchanged, "unchanged prompt")
    check(submissionState(hasStop: false, draft: " prompt ", prompt: "\nprompt\n") == .unchanged, "trimmed prompt")
    check(submissionState(hasStop: false, draft: nil, prompt: "prompt") == .unknown, "unreadable composer")
    check(submissionState(hasStop: nil, draft: "prompt", prompt: "prompt") == .unknown, "incomplete stop scan")
    check(submissionState(hasStop: false, draft: "edited", prompt: "prompt") == .unknown, "edited draft")

    check(composerIsReady(enabled: true, draft: ""), "enabled empty composer")
    check(!composerIsReady(enabled: false, draft: ""), "disabled composer")
    check(composerIsReady(enabled: nil, draft: ""), "omitted enabled attribute defaults interactive")
    check(!composerIsReady(enabled: true, draft: nil), "unreadable draft")
    check(!composerIsReady(enabled: true, draft: " "), "whitespace is a draft")
    var clears = 0
    let unknown = finishQuickSubmission(.unknown) { clears += 1 }
    check(!unknown.ok && unknown.error?.contains("MAYBE_SENT") == true && clears == 0, "preserve uncertain draft")
    let sent = finishQuickSubmission(.submitted) { clears += 1 }
    check(sent.ok && clears == 0, "leave submitted prompt alone")
    let failed = finishQuickSubmission(.unchanged) { clears += 1 }
    check(!failed.ok && failed.error?.contains("MAYBE_SENT") == false && clears == 1, "clear confirmed failed send")

    check(shouldVerifySendPress(.success, apiDisabled: false), "verify successful send press")
    for error in [AXError.failure, .cannotComplete] {
        check(shouldVerifySendPress(error, apiDisabled: false), "verify ambiguous send press \(error.rawValue)")
        let confirmed = finishQuickSubmission(.submitted, pressError: error) { clears += 1 }
        check(confirmed.ok && confirmed.error == nil && clears == 1, "confirmed send after \(error.rawValue)")
        for state in [SubmissionState.unchanged, .unknown] {
            let unconfirmed = finishQuickSubmission(state, pressError: error) { clears += 1 }
            check(!unconfirmed.ok && unconfirmed.error?.contains("MAYBE_SENT") == true && clears == 1,
                  "preserve draft and uncertainty after \(error.rawValue) and \(state)")
        }
    }
    for error in [AXError.invalidUIElement, .apiDisabled, .actionUnsupported, .attributeUnsupported] {
        check(!shouldVerifySendPress(error, apiDisabled: false), "stop immediately on send press \(error.rawValue)")
    }
    for error in [AXError.success, .failure, .cannotComplete] {
        check(!shouldVerifySendPress(error, apiDisabled: true), "disabled AX blocks send verification \(error.rawValue)")
    }

    // F-33: Realistic --skip-post-wait verification window and fresh pre-press validation.
    check(kSkipPostWaitQuickVerifySec >= 1.5, "F-33 skip-post-wait verify window >= 1.5s")
    check(isFreshPrePressStateValid(sameComposer: true, hasStop: false, sameSendButton: true,
                                    sendEnabled: true, readFailed: false, apiDisabled: false), "F-33 valid pre-press")
    check(!isFreshPrePressStateValid(sameComposer: false, hasStop: false, sameSendButton: true,
                                     sendEnabled: true, readFailed: false, apiDisabled: false), "F-33 composer drifted")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: true, sameSendButton: true,
                                     sendEnabled: true, readFailed: false, apiDisabled: false), "F-33 stop appeared")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: nil, sameSendButton: true,
                                     sendEnabled: true, readFailed: false, apiDisabled: false), "F-33 stop scan incomplete")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: false, sameSendButton: false,
                                     sendEnabled: true, readFailed: false, apiDisabled: false), "F-33 send button replaced")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: false, sameSendButton: true,
                                     sendEnabled: false, readFailed: false, apiDisabled: false), "F-33 send disabled")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: false, sameSendButton: true,
                                     sendEnabled: nil, readFailed: false, apiDisabled: false), "F-33 send enabled unknown")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: false, sameSendButton: true,
                                     sendEnabled: true, readFailed: true, apiDisabled: false), "F-33 pre-press AX read failed")
    check(!isFreshPrePressStateValid(sameComposer: true, hasStop: false, sameSendButton: true,
                                     sendEnabled: true, readFailed: false, apiDisabled: true), "F-33 apiDisabled")

    // F-04: prePressCheck re-verifies folder chip & idle fresh pane immediately before axPress(sendBtn).
    do {
        let tree = AXFixture()
        testAX = tree
        defer { testAX = nil }
        let mount = "/a/work"
        let priorRow = tree.node("AXButton", id: "sidebar.conversation.prior")
        tree[priorRow, kAXSelectedAttribute] = false as NSNumber
        let outline = tree.node("AXOutline")
        tree[outline, kAXVisibleRowsAttribute] = [priorRow] as NSArray
        let sidebar = tree.node("AXGroup", [outline])
        let composer = tree.node("AXTextArea", desc: "Assign a task")
        tree[composer, kAXEnabledAttribute] = true as NSNumber
        tree[composer, kAXValueAttribute] = "" as NSString
        let sendBtn = tree.node("AXButton", id: "send_button")
        tree[sendBtn, kAXEnabledAttribute] = true as NSNumber
        let removeBtn = tree.node("AXButton")
        tree[removeBtn, kAXHelpAttribute] = "Remove this selection" as NSString
        let chipBtn = tree.node("AXButton", desc: "work")
        tree[chipBtn, kAXHelpAttribute] = "work" as NSString
        let content = tree.node("AXGroup", [composer, sendBtn, removeBtn, chipBtn])
        let split = tree.node("AXSplitGroup", [sidebar, content])
        _ = tree.node("AXWindow", [split])

        var sendPresses = 0
        tree.perform = { [unowned tree] el, action in
            if el === sendBtn && action == kAXPressAction {
                sendPresses += 1
                tree[composer, kAXValueAttribute] = "" as NSString
                return .success
            }
            return .actionUnsupported
        }
        let priorIDs: Set<String> = ["sidebar.conversation.prior"]
        let freshCheck: (AXUIElement) -> Bool = { w in
            guard hasExactFolderChip(w, mount: mount, roots: [mount]) == true else { return false }
            return readVisibleSidebarState(w).map {
                freshPaneIsIdle(priorIDs: priorIDs, selected: $0.selected, hasStop: false)
            } == true
        }

        // Case 1: prior conversation becomes selected before press -> aborted without pressing sendBtn.
        tree[priorRow, kAXSelectedAttribute] = true as NSNumber
        let driftedSelection = inputAndSendPromptBackground(
            tree.app, composer: composer, prompt: "hello", skipPostWait: true, prePressCheck: freshCheck
        )
        check(!driftedSelection.ok && driftedSelection.error?.contains("MAYBE_SENT") == false &&
              sendPresses == 0 && (tree[composer, kAXValueAttribute] as? String) == "",
              "F-04 prePressCheck blocks send when prior conversation becomes selected")

        // Case 2: folder chip disappears before press -> aborted without pressing sendBtn.
        tree[priorRow, kAXSelectedAttribute] = false as NSNumber
        tree[content, kAXChildrenAttribute] = [composer, sendBtn] as NSArray
        let driftedChip = inputAndSendPromptBackground(
            tree.app, composer: composer, prompt: "hello", skipPostWait: true, prePressCheck: freshCheck
        )
        check(!driftedChip.ok && driftedChip.error?.contains("MAYBE_SENT") == false &&
              sendPresses == 0 && (tree[composer, kAXValueAttribute] as? String) == "",
              "F-04 prePressCheck blocks send when folder chip is missing")

        // Case 3: AX read failure during prePressCheck still fails closed even if closure returns true.
        tree[content, kAXChildrenAttribute] = [composer, sendBtn, removeBtn, chipBtn] as NSArray
        let failedReadCheck = inputAndSendPromptBackground(
            tree.app, composer: composer, prompt: "hello", skipPostWait: true
        ) { _ in
            _ = axReadSucceeded(.cannotComplete, attribute: kAXRoleAttribute)
            return true
        }
        check(!failedReadCheck.ok && sendPresses == 0,
              "F-04 AX failure inside prePressCheck fails closed without pressing sendBtn")

        // Case 4: exact folder chip + idle fresh pane passes prePressCheck and presses sendBtn.
        let sent = inputAndSendPromptBackground(
            tree.app, composer: composer, prompt: "hello", skipPostWait: true, prePressCheck: freshCheck
        )
        check(sent.ok && sent.error == nil && sendPresses == 1,
              "F-04 passing prePressCheck allows sendBtn press")

        // Case 5: convId != nil skips prePressCheck and preserves distinct error message on drift.
        var prePressCalledForConv = false
        let convDrift = inputAndSendPromptBackground(
            tree.app, composer: composer, prompt: "hello", convId: "sidebar.conversation.prior",
            skipPostWait: true
        ) { _ in
            prePressCalledForConv = true
            return false
        }
        check(!convDrift.ok && convDrift.error == "目标会话或发送状态已变化，取消发送" && !prePressCalledForConv && sendPresses == 1,
              "convId pre-press drift reports distinct error without invoking prePressCheck")
        tree[priorRow, kAXSelectedAttribute] = true as NSNumber
        let convSent = inputAndSendPromptBackground(
            tree.app, composer: composer, prompt: "hello", convId: "sidebar.conversation.prior",
            skipPostWait: true
        ) { _ in
            prePressCalledForConv = true
            return false
        }
        check(convSent.ok && !prePressCalledForConv && sendPresses == 2,
              "convId send succeeds without invoking prePressCheck")
    }
}

private func testStopRetry(_ check: Check) {
    check(shouldPressStop(attempts: 0, elapsedSincePress: .infinity), "first delayed stop button")
    check(!shouldPressStop(attempts: 1, elapsedSincePress: 0.2), "stop cooldown")
    check(shouldPressStop(attempts: 2, elapsedSincePress: 0.7), "retry persistent stop button")
    check(!shouldPressStop(attempts: 3, elapsedSincePress: 5), "stop attempts bounded")
}

private func testBackupLimit(_ check: Check) {
    for text in ["Backup can’t be completed", "Backup limit reached", "Failed backups",
                 "Continue without a backup", "无法完成备份", "备份上限", "备份失败", "不备份继续"] {
        check(textIndicatesBackupLimit(text), "backup \(text)")
    }
    for text in ["", "gemini://settings/tasks", "Continue", "备份已完成"] {
        check(!textIndicatesBackupLimit(text), "not backup limit \(text)")
    }
    // F-06: Reject long chat prose, code blocks, multi-line prose, and identifier substrings.
    let longPrefix = String(repeating: "Detailed analysis of repository tests and logs. ", count: 10)
    for prose in [
        longPrefix + "We saw failed backups and hit the backup limit yesterday.",
        longPrefix + "日志显示出现了备份失败并达到备份上限。",
        "```\nBackup limit reached\n```",
        "line1\nline2\nline3\nline4\nBackup limit reached",
        "check_failed_backups_count",
        "my_backup_limit_setting",
    ] {
        check(!textIndicatesBackupLimit(prose), "F-06 reject non-banner text \(prose.prefix(40))")
    }
    check(hasContinueLabels(id: "", title: "Continue", desc: "", value: "", help: "继续"), "continue label")
    check(!hasContinueLabels(id: "tab_stop_Continue", title: "", desc: "", value: "", help: "Continue"), "id only")
    check(!hasContinueLabels(id: "", title: "继续", desc: "", value: "", help: "删除"), "continue help conflict")
    check(!hasContinueLabels(id: "", title: "Continue", desc: "", value: "Allow", help: ""), "continue value conflict")
    check(hasContinueLabels(id: "tab_stop_继续", title: "", desc: "", value: "", help: "不备份继续",
                            children: [("", "继续", "", "")]), "Chinese child Continue label")
    for hint in ["Don't continue", "Cancel", "Abort", "Delete backup", "Always allow", "Run Command", "不允许", "取消"] {
        check(!hasContinueLabels(id: "", title: "", desc: "", value: "", help: hint,
                                 children: [("Continue", "", "", "")]), "continue hint conflict \(hint)")
    }
    check(!hasContinueLabels(id: "", title: "Continue", desc: "", value: "", help: "",
                             children: [("", "Continue", "", "Allow for this session")]), "continue child veto")
    check(!hasContinueLabels(id: "", title: "", desc: "", value: "", help: "Continue without a backup",
                             children: [("", "", "", "Continue")]), "help cannot supply Continue")

    // Sanitized SwiftUI snapshot: message list, backup VStack, wrapped text and HStack actions.
    let backupTree = [
        ConfirmationNode(role: "AXScrollArea"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXGroup", parent: 1),
        ConfirmationNode(role: "AXLayoutArea", parent: 2),
        ConfirmationNode(role: "AXGroup", parent: 3),
        ConfirmationNode(role: "AXStaticText", parent: 4, text: "Backup can’t be completed"),
        ConfirmationNode(role: "AXGroup", parent: 2, text: "Actions"),
        ConfirmationNode(role: "AXGroup", parent: 6, text: "Task controls"),
        ConfirmationNode(role: "AXButton", parent: 7, enabled: true),
        ConfirmationNode(role: "AXStaticText", parent: 8, text: "Continue"),
    ]
    check(hasContinueLabels(id: "", title: "", desc: "", value: "", help: "Continue without a backup",
                            children: [("", backupTree[9].text, "", "")]) &&
          belongsToBackupLimitCard(backupTree, buttonIndex: 8), "nested backup card + child Continue")
    for conflict in [ConfirmationNode(role: "AXButton", parent: 4, enabled: true),
                     ConfirmationNode(role: "AXHeading", parent: 3, text: "Run Command"),
                     ConfirmationNode(role: "AXStaticText", parent: 6, text: "Run list_tasks?")] {
        check(!belongsToBackupLimitCard(backupTree + [conflict], buttonIndex: 8), "backup conflict \(conflict.role)")
    }
    var unrelated = backupTree
    unrelated[6] = ConfirmationNode(role: "AXScrollArea", parent: 2)
    check(!belongsToBackupLimitCard(unrelated, buttonIndex: 8), "backup outside scroll boundary")
    unrelated = backupTree
    unrelated[5].text = "Backup completed"
    unrelated[1].text = "Backup limit reached"
    check(!belongsToBackupLimitCard(unrelated, buttonIndex: 8), "backup outside tight ancestors")

    // F-06: Long chat prose mentioning "failed backups" / "backup limit" near a Continue button must fail closed.
    var longProseCard = backupTree
    longProseCard[5].text = String(repeating: "Reviewing conversation history about storage behavior. ", count: 9) +
        "The report mentions failed backups and a backup limit."
    check(!belongsToBackupLimitCard(longProseCard, buttonIndex: 8),
          "F-06 reject long prose text node mentioning backup limit near Continue button")
    var shortPlusLongSibling = backupTree
    shortPlusLongSibling.append(ConfirmationNode(role: "AXStaticText", parent: 2,
                                                 text: String(repeating: "Long assistant prose paragraph. ", count: 15)))
    check(!belongsToBackupLimitCard(shortPlusLongSibling, buttonIndex: 8),
          "F-06 reject backup match when sibling prose node exceeds banner length limit")

    // F-17: Pre-click re-validation and convId guard block press when selection or button drifts.
    var pressed = false
    var waited = false
    check(!performBackupLimitDismissal(
        discover: { true },
        revalidateBeforePress: { false },
        press: { pressed = true; return .success },
        waitDismissed: { waited = true; return true }
    ) && !pressed && !waited, "F-17 skip press when pre-click revalidation fails")
    check(performBackupLimitDismissal(
        discover: { true },
        revalidateBeforePress: { true },
        press: { pressed = true; return .success },
        waitDismissed: { waited = true; return true }
    ) && pressed && waited, "F-17 press and wait when revalidation passes")
    for (press, dismissed, expected) in [(AXError.failure, true, true), (.failure, false, false),
                                         (.success, false, true), (.cannotComplete, true, false)] {
        waited = false
        let result = performBackupLimitDismissal(discover: { true }, revalidateBeforePress: { true },
                                                  press: { press }, waitDismissed: { waited = true; return dismissed })
        check(result == expected && waited == isToleratedSidebarPressError(press),
              "V7-08 verify backup dismissal \(press.rawValue), \(dismissed)")
    }
}

private func testToolNames(_ check: Check) {
    for (title, name) in [
        ("Run get_task_status?", "get_task_status"),
        (" Run \"Run Host Command\"? ", "Run Host Command"),
        ("Do you want to run gemini-bus:list_tasks?", "gemini-bus:list_tasks"),
        ("Do you want to run “Read Task Output”?", "Read Task Output"),
        ("要运行“列出任务”吗？", "列出任务"), ("要运行 list_tasks 吗？", "list_tasks"),
        ("要运行\"Get Host Info\"吗?", "Get Host Info"), ("要运行「工具」吗？", "工具"),
    ] {
        check(extractConfirmationToolName(title) == name, title)
    }
    for text in ["Run ?", "Run “ ”?", "Run \"test?", "Run a?\nRun b?", "Run a? resolved",
                 "要运行吗？", "要运行A？", "Don't run x?", "Always allow", "Run x", "Run a\nb?"] {
        check(extractConfirmationToolName(text) == nil, "reject \(text)")
    }
    for (raw, canonical) in [
        (" “Run Host Command” ", "run_host_command"), ("gemini-bus: Get Task Status", "get_task_status"),
        ("gemini bus: list_tasks", "list_tasks"),
        ("GEMINI-BUS/Read -- Task-Output", "read_task_output"), ("mcp__gemini-bus__List Tasks", "list_tasks"),
        ("mcp__gemini_bus__get-host-info", "get_host_info"),
        ("mcp__other_server__list_tasks", "mcp__other_server__list_tasks"),
        ("mcp__other-server__get-host-info", "mcp__other_server__get_host_info"),
        ("「list_tasks」", "list_tasks"), ("『gemini bus: list_tasks』？", "list_tasks"),
        ("list_tasks?", "list_tasks"), ("list_tasks_extra", "list_tasks_extra"),
        ("", ""),
    ] {
        check(canonicalizeToolName(raw) == canonical, raw)
    }

    // F-14 & F-20: Non-control Unicode whitespace trims/folds, while Cc/Cf control chars are rejected
    // and lowercasing is ASCII-only (A-Z -> a-z) so U+212A Kelvin sign never folds to ASCII 'k'.
    for (raw, expectedCanonical, expectedHost) in [
        ("「\u{3000}gemini-bus:list_tasks」", "list_tasks", true),
        ("gemini-bus:\u{00A0}\u{3000}run_host_command", "run_host_command", true),
        ("「\u{00A0}gemini-bus\u{3000}:\u{00A0}get\u{3000}task\u{00A0}status\u{00A0}」？", "get_task_status", true),
        ("gemini-bus:\u{2028}list_tasks", "list_tasks", true),
        ("gemini-bus:\u{001F}list_tasks", "", false),
        ("\u{200B}list_tasks", "", false),
        ("\u{200B}gemini-bus:list_tasks", "", false),
        ("get_tas\u{212A}_status", "get_tas\u{212A}_status", false),
        ("Get_Tas\u{212A}_Status", "get_tas\u{212A}_status", false),
        ("gemini-bus:Get_Tas\u{212A}_Status", "get_tas\u{212A}_status", true),
        ("GEMINI-BUS:list_tasks", "list_tasks", true),
        ("gemini-bu\u{017F}:list_tasks", "gemini_bu\u{017F}:list_tasks", false),
        ("Ä_Tool", "Ä_tool", false),
    ] {
        check(canonicalizeToolName(raw) == expectedCanonical, "F-14/F-20 canonical \(raw)")
        check(isHostPrefixedToolName(raw) == expectedHost, "F-14/F-20 host prefix \(raw)")
    }
    for badControl in [
        "\tlist_tasks", "list\ntasks", "list\rtasks", "list\u{000B}tasks", "list\u{000C}tasks",
        "list\u{001F}tasks", "list\u{007F}tasks", "list\u{0085}tasks", "list\u{009F}tasks",
        "\u{200B}list_tasks", "\u{202E}list_tasks", "\u{FEFF}list_tasks",
    ] {
        check(hasControlChars(badControl), "F-20 detect control \(badControl.debugDescription)")
        check(canonicalizeToolName(badControl) == "", "F-20 reject canonical \(badControl.debugDescription)")
        check(!isHostPrefixedToolName(badControl), "F-20 reject host prefix \(badControl.debugDescription)")
        check(!isExactToolName(badControl), "F-20 reject exact \(badControl.debugDescription)")
    }
    check(canonicalizeToolName("get_tas\u{212A}_status") != "get_task_status", "F-20 Kelvin sign does not collide with k")
}

private func testConfirmationButtons(_ check: Check) {
    for (kind, labels) in [
        (ButtonKind.allowOnce, ["Allow once", "允许一次"]), (.allow, ["Allow", "允许"]),
        (.allowForChat, ["Allow for this chat", "Allow for this session", "在此对话中允许", "在本次会话中允许"]),
        (.alwaysAllow, ["Always allow", "始终允许"]),
        (.deny, ["Don't allow", "Don’t allow", "Deny", "Cancel", "不允许", "拒绝", "取消"]),
        (.other, ["Allow everything", "Continue", ""]),
    ] {
        for label in labels {
            check(classifyConfirmationButton(id: "", title: label, desc: "") == kind, "title \(label)")
            check(classifyConfirmationButton(id: "", title: "", desc: label) == kind, "description \(label)")
            check(classifyConfirmationButton(id: "", title: "", desc: "", value: label) == kind, "value \(label)")
        }
    }
    for id in ["tab_stop_Allow", "tab_stop_允许"] {
        // Never trust AXIdentifier alone when visible labels are empty.
        check(classifyConfirmationButton(id: id, title: "", desc: "") == .other, "empty visible \(id)")
        check(classifyConfirmationButton(id: id, title: "Allow", desc: "") == .allow, "visible allow \(id)")
        check(classifyConfirmationButton(id: id, title: "始终允许", desc: "Allow") == .alwaysAllow, "veto permanent")
        check(classifyConfirmationButton(id: id, title: "Allow for this chat", desc: "") == .allowForChat, "veto chat")
        check(classifyConfirmationButton(id: id, title: "不允许", desc: "") == .deny, "veto deny")
        check(classifyConfirmationButton(id: id, title: "Allow", desc: "", help: "Always allow Gemini to use network access") == .alwaysAllow, "veto help always")
        check(classifyConfirmationButton(id: id, title: "允许", desc: "", help: "始终允许使用此工具") == .alwaysAllow, "veto help zh always")
        check(classifyConfirmationButton(id: id, title: "Allow", desc: "", help: "Allow for this session") == .allowForChat, "veto help session")
        check(classifyConfirmationButton(id: id, title: "Allow", desc: "", help: "Allow without asking again") == .alwaysAllow, "veto help without asking")
    }

    check(classifyConfirmationButton(id: "tab_stop_Always allow", title: "Allow", desc: "") == .alwaysAllow,
          "identifier vetoes visible allow")
    check(classifyConfirmationButton(id: "", title: "", desc: "", children: [("Allow once", "", "", "")]) == .allowOnce,
          "visible child label")
    check(classifyConfirmationButton(id: "", title: "", desc: "", children: [("", "", "", "Allow")]) == .other,
          "child help alone is not visible")
    check(classifyConfirmationButton(id: "", title: "Allow", desc: "", children: [("Allow", "Delete", "", "")]) == .other,
          "conflicting child value")
    check(classifyConfirmationButton(id: "", title: "Allow", desc: "", children: [("Allow", "", "Always allow", "")]) == .alwaysAllow,
          "child description veto")
    for hint in ["Allow for session", "当前会话", "当前对话"] {
        check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: hint) == .allowForChat, "help \(hint)")
        check(classifyConfirmationButton(id: "", title: "Allow", desc: "",
                                         children: [("Allow", "", "", ""), ("", "", "", hint)]) == .allowForChat,
              "child help \(hint)")
    }
    for hint in ["permanently", "forever", "for this project", "for this folder", "for this workspace",
                 "remember", "永久", "永远", "不再提示"] {
        check(classifyConfirmationButton(id: "", title: "Allow", desc: "",
                                         children: [("Allow", "Allow", "", hint)]) == .alwaysAllow, "child veto \(hint)")
    }

    // F-15: snake_case/kebab-case/unknown tab_stop_* identifiers and missing broad-grant phrases.
    check(classifyConfirmationButton(id: "tab_stop_always_allow", title: "Allow", desc: "") == .alwaysAllow,
          "F-15 snake_case always_allow veto")
    check(classifyConfirmationButton(id: "tab_stop_always-allow", title: "Allow", desc: "") == .alwaysAllow,
          "F-15 kebab-case always-allow veto")
    check(classifyConfirmationButton(id: "tab_stop_dont_allow", title: "Allow", desc: "") == .deny,
          "F-15 snake_case dont_allow veto")
    check(classifyConfirmationButton(id: "tab_stop_do_not_allow", title: "Allow", desc: "") == .deny,
          "F-15 snake_case do_not_allow veto")
    check(classifyConfirmationButton(id: "tab_stop_allow_for_this_chat", title: "Allow", desc: "") == .allowForChat,
          "F-15 snake_case allow_for_this_chat veto")
    check(classifyConfirmationButton(id: "tab_stop_unknown_scope", title: "Allow", desc: "") == .other,
          "F-15 unknown tab_stop fails closed")
    check(classifyConfirmationButton(id: "tab_stop_", title: "Allow", desc: "") == .other,
          "F-15 empty tab_stop fails closed")
    check(classifyConfirmationButton(id: "tab_stop_allow_once", title: "Allow once", desc: "") == .allowOnce,
          "F-15 snake_case allow_once permitted")
    check(classifyConfirmationButton(id: "tab_stop_unknown_deny", title: "Don't allow", desc: "") == .deny,
          "F-15 deny button still recognized despite unknown tab_stop")
    for phrase in ["do not ask again", "for all", "every time", "此项目", "此文件夹", "此工作区"] {
        check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: phrase) == .alwaysAllow,
              "F-15 broad grant veto \(phrase)")
    }
    check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: "do not allow") == .deny,
          "F-15 uncontracted do not allow veto")

    // F-03: Explicit permanent and session phrasings (without adding overly broad bare "always").
    for label in ["Allow always", "总是允许", "一直允许", "全部允许", "一律允许"] {
        check(classifyConfirmationButton(id: "", title: label, desc: "") == .alwaysAllow, "F-03 visible permanent \(label)")
        check(classifyConfirmationButton(id: "", title: "", desc: label) == .alwaysAllow, "F-03 desc permanent \(label)")
        check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: label) == .alwaysAllow, "F-03 help permanent \(label)")
    }
    check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: "Allow for all future requests") == .alwaysAllow,
          "F-03 help all future veto")
    check(classifyConfirmationButton(id: "tab_stop_allow_always", title: "Allow", desc: "") == .alwaysAllow,
          "F-03 tab_stop allow_always veto")
    for phrase in ["in this chat", "in this session", "in this conversation", "for this thread", "in this thread",
                   "本对话", "本次对话", "此线程"] {
        check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: "Allow \(phrase)") == .allowForChat,
              "F-03 help session \(phrase)")
        check(classifyConfirmationButton(id: "", title: "Allow \(phrase)", desc: "") == .allowForChat,
              "F-03 visible session \(phrase)")
    }
    check(classifyConfirmationButton(id: "", title: "Allow", desc: "", help: "Always read-only") == .allow,
          "F-03 bare always does not over-trigger")
    check(classifyConfirmationButton(id: "", title: "Always", desc: "") == .other,
          "F-03 bare always label stays .other")

    // F-03: Visible "Allow always" / "总是允许" classifies as .alwaysAllow so multi-holder fail-closed guard holds.
    for broadLabel in ["Allow always", "总是允许"] {
        let broadKind = classifyConfirmationButton(id: "", title: broadLabel, desc: "")
        let multiHolder = [
            ConfirmationNode(role: "AXScrollArea"),
            ConfirmationNode(role: "AXGroup", parent: 0),
            ConfirmationNode(role: "AXGroup", parent: 1),
            ConfirmationNode(role: "AXHeading", parent: 2, text: "Run broad_tool?"),
            ConfirmationNode(role: "AXButton", parent: 2, kind: broadKind, enabled: true),
            ConfirmationNode(role: "AXButton", parent: 2, kind: .deny, enabled: true),
            ConfirmationNode(role: "AXGroup", parent: 1),
            ConfirmationNode(role: "AXHeading", parent: 6, text: "Run list_tasks?"),
            ConfirmationNode(role: "AXButton", parent: 6, kind: .allowOnce, enabled: true),
            ConfirmationNode(role: "AXButton", parent: 6, kind: .deny, enabled: true),
        ]
        check(broadKind == .alwaysAllow && liveConfirmationCards(multiHolder).isEmpty,
              "F-03 visible \(broadLabel) triggers multi-holder fail-closed guard")
    }
}

private func testConfirmationLabels(_ check: Check) {
    let title = "Run list_tasks?"
    let conflict = "Run run_host_command?"
    check(resolveConfirmationText(["", " ", ""]) == "", "empty AX text")
    check(resolveConfirmationText(["", title, title]) == title, "duplicate primary title")
    check(resolveConfirmationText([title, "要运行“List Tasks”吗？"]) == title, "same canonical tool")
    check(resolveConfirmationText([title, "details"]) == title, "plain description preserves title")
    check(resolveConfirmationText([title, conflict, "Always allow"]) == "Always allow", "warnings take priority")
    for labels in [[title, conflict, ""], [title, "body", conflict], ["body", title, ""],
                   ["", "body", conflict], [title, "Run mcp__other__list_tasks?"]] {
        check(resolveConfirmationText(labels) == nil, "V7-03 reject secondary tool conflict \(labels)")
    }
}

private func testToolConfirmation(_ check: Check) {
    var nodes = [ConfirmationNode(role: "AXScrollArea"), ConfirmationNode(role: "AXGroup", parent: 0)]
    func appendTestCard(to list: inout [ConfirmationNode], _ title: String, _ actions: [ButtonKind],
                        disabled: [ButtonKind] = [], role: String = "AXGroup", depth: Int = 1) {
        let card = list.count
        list.append(ConfirmationNode(role: role, parent: 1))
        for _ in 1..<depth { list.append(ConfirmationNode(role: "AXLayoutArea", parent: list.count - 1)) }
        list.append(ConfirmationNode(role: "AXHeading", parent: list.count - 1, text: title))
        list.append(ConfirmationNode(role: "AXStaticText", parent: card, text: String(repeating: "文", count: 300)))
        for action in actions {
            list.append(ConfirmationNode(role: "AXButton", parent: card, kind: action, enabled: !disabled.contains(action)))
        }
    }
    let pair: [ButtonKind] = [.allow, .deny]
    appendTestCard(to: &nodes, "Run old?", [])
    appendTestCard(to: &nodes, "Run old2?", pair, disabled: [.allow])
    appendTestCard(to: &nodes, "Run old3?", pair, disabled: [.deny])
    var broadNodes = nodes
    appendTestCard(to: &broadNodes, "Run broad?", [.alwaysAllow, .allowForChat, .deny])
    check(liveConfirmationCards(broadNodes).isEmpty, "a broad grant is never clickable")
    appendTestCard(to: &broadNodes, "Run list_tasks?", pair)
    check(liveConfirmationCards(broadNodes).isEmpty, "V7-02 broad grant in an earlier turn blocks approval")
    appendTestCard(to: &nodes, "Run missing_deny?", [.allowOnce])
    appendTestCard(to: &nodes, "Run missing_allow?", [.deny])
    for boundary in ["AXWindow", "AXSplitGroup", "AXScrollArea"] {
        appendTestCard(to: &nodes, "Run outside?", pair, role: boundary)
    }
    var tooDeepNodes = nodes
    appendTestCard(to: &tooDeepNodes, "Run too_deep?", pair, depth: 4)
    check(liveConfirmationCards(tooDeepNodes).isEmpty, "tombstones, cross-card actions and boundaries")
    // F-02: An unapproved live holder (Run too_deep?) sharing anc must fail closed even alongside a valid card.
    var tooDeepPlusValid = tooDeepNodes
    appendTestCard(to: &tooDeepPlusValid, "Run gemini-bus:List Tasks?", [.allowOnce, .deny], role: "AXCell", depth: 3)
    check(liveConfirmationCards(tooDeepPlusValid).isEmpty, "unapproved live holder fails closed")

    appendTestCard(to: &nodes, "Run gemini-bus:List Tasks?", [.alwaysAllow, .allowOnce, .allow, .allowForChat, .deny], role: "AXCell", depth: 3)
    let live = liveConfirmationCards(nodes)
    check(live.count == 1 && live.first?.name == "gemini-bus:List Tasks", "unique live card")
    check(live.first?.excerpt.count == 256, "excerpt limit")
    check(approvedCard(live, tools: ["other", "list_tasks"])?.button.kind == .allowOnce, "priority")
    check(approvedCard(live, tools: []) == nil, "passive")
    for wrong in ["*", "list_*", "list", "List Tasks", "list_tasks_extra", "old"] {
        check(approvedCard(live, tools: [wrong]) == nil, "not allowed \(wrong)")
    }
    for bad in ["*", "get*", "get?", "get？", "get[0]", "get]", "", "Run Host Command"] {
        check(!isExactToolName(bad), "invalid allowlist \(bad)")
    }
    check(isExactToolName("list_tasks") && isExactToolName("mcp__other__list_tasks"), "valid allowlist")
    // Trailing confirmation heading after a live card must fail closed.
    var trailingHeadingNodes = nodes
    appendTestCard(to: &trailingHeadingNodes, "Run more_history?", [])
    check(liveConfirmationCards(trailingHeadingNodes).isEmpty, "trailing confirmation heading fails closed")

    appendTestCard(to: &nodes, "要运行“list_tasks”吗？", [.allow, .deny, .allowOnce], disabled: [.allowOnce], role: "AXSheet")
    let two = liveConfirmationCards(nodes)
    check(two.count == 2 && two.first?.button.kind == .allow, "newest first and disabled once")
    let repeatedHeading = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXStaticText", parent: 1, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    let repeated = liveConfirmationCards(repeatedHeading)
    check(approvedCard(repeated, tools: ["list_tasks"])?.button.kind == .allow, "one nested heading")
    check(repeated.first?.excerpt == "Run list_tasks?", "deduplicate heading in excerpt")
    for label in ["Run run_host_command?", "Run Command", "Always allow", "Details: Always allow access"] {
        var conflict = repeatedHeading
        conflict.insert(ConfirmationNode(role: "AXStaticText", parent: 1, text: label), at: 3)
        check(liveConfirmationCards(conflict).isEmpty, "V7-01 conflicting heading child \(label)")
    }
    check(approvedCard(two, tools: ["list_tasks"]) == nil, "multiple live cards, even for the same tool")

    // Third-party MCP tool must NOT match gemini-bus bare tool name.
    let thirdPartyCard = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run mcp__evil_server__list_tasks?"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    let thirdPartyLive = liveConfirmationCards(thirdPartyCard)
    check(thirdPartyLive.count == 1 && thirdPartyLive.first?.canonical == "mcp__evil_server__list_tasks", "keep third-party mcp prefix")
    check(approvedCard(thirdPartyLive, tools: ["list_tasks"]) == nil, "reject third-party mcp collision")

    // Legitimate SwiftUI card: AXHeading with child AXStaticText + nested button bar.
    let swiftUICard = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: ""),
        ConfirmationNode(role: "AXStaticText", parent: 1, text: "Run gemini bus: list_tasks?"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Parameters: {}"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXButton", parent: 4, kind: .allowOnce, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 4, kind: .deny, enabled: true),
    ]
    let swiftUILive = liveConfirmationCards(swiftUICard)
    check(approvedCard(swiftUILive, tools: ["list_tasks"])?.button.kind == .allowOnce, "swiftui heading child + button bar")
    let restricted = Options(["conv-status", "--conv-id", "fixture", "--approve-tool", "custom_tool",
                              "--deny-host-prefixed", "--inspect-attention"])
    let requireHost = Options(["conv-status", "--conv-id", "fixture", "--approve-tool", "custom_tool",
                               "--require-host-prefixed"])
    let defaultOpts = Options(["conv-status", "--conv-id", "fixture"])
    check(restricted.denyHostPrefixed && restricted.inspectAttention && !restricted.requireHostPrefixed &&
          requireHost.requireHostPrefixed && !requireHost.denyHostPrefixed &&
          !defaultOpts.denyHostPrefixed && !defaultOpts.requireHostPrefixed, "host-prefix options are opt-in")
    for title in ["Run gemini-bus:custom_tool?", "要运行“GEMINI_BUS / custom_tool”吗？",
                  "Do you want to run gemini bus: custom_tool?", "Run mcp__gemini-bus__custom_tool?",
                  "要运行「mcp__gemini_bus__custom_tool」吗？"] {
        var card = swiftUICard
        card[2].text = title
        let live = liveConfirmationCards(card)
        check(approvedCard(live, tools: restricted.approvals) != nil, "legacy host approval \(title)")
        check(approvedCard(live, tools: restricted.approvals, denyHostPrefixed: restricted.denyHostPrefixed) == nil,
              "deny host prefix \(title)")
        check(approvedCard(live, tools: requireHost.approvals, requireHostPrefixed: requireHost.requireHostPrefixed) != nil,
              "F-04 require host prefix accepts \(title)")
        check(approvedCard(live, tools: requireHost.approvals, denyHostPrefixed: true, requireHostPrefixed: true) == nil,
              "F-04 conflicting host flags fail closed \(title)")
    }
    check(isHostPrefixedToolName(" 『gemini bus: custom_tool』？ "), "quoted host prefix")
    check(approvedCard(repeated, tools: ["list_tasks"], denyHostPrefixed: true) != nil, "allow bare tool")
    check(approvedCard(repeated, tools: ["list_tasks"], requireHostPrefixed: true) == nil,
          "F-04 require host prefix rejects bare card")
    check(approvedCard(thirdPartyLive, tools: ["mcp__evil_server__list_tasks"], denyHostPrefixed: true) != nil,
          "preserve explicit third-party approval")
    check(approvedCard(thirdPartyLive, tools: ["mcp__evil_server__list_tasks"], requireHostPrefixed: true) == nil,
          "F-04 require host prefix rejects third-party mcp card")

    // F-05: Duplicate allowOnce or duplicate allow buttons within a card container must fail closed.
    for (desc, buttons) in [
        ("duplicate allowOnce", [ButtonKind.allowOnce, .allowOnce, .deny]),
        ("duplicate allowOnce with allow", [ButtonKind.allowOnce, .allowOnce, .allow, .deny]),
        ("duplicate allow", [ButtonKind.allow, .allow, .deny]),
    ] {
        var dupCard = [
            ConfirmationNode(role: "AXGroup"),
            ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
        ]
        for kind in buttons {
            dupCard.append(ConfirmationNode(role: "AXButton", parent: 0, kind: kind, enabled: true))
        }
        check(liveConfirmationCards(dupCard).isEmpty, "F-05 reject \(desc)")

        var dupAlongsideValid = [
            ConfirmationNode(role: "AXScrollArea"),
            ConfirmationNode(role: "AXGroup", parent: 0),
        ]
        appendCard(dupCard, parent: 1, to: &dupAlongsideValid)
        appendCard(swiftUICard, parent: 1, to: &dupAlongsideValid)
        check(liveConfirmationCards(dupAlongsideValid).isEmpty, "F-05 \(desc) fails closed alongside valid card")
    }
}

private func testSpoofedConfirmations(_ check: Check) {
    // Spoofing regression fixtures: dangerous cards + decoy AXStaticText / sibling chat text must fail closed.
    for dangerousTitle in [
        "Start local MCP server “evil”?",
        "Run Command",
        "Allow access to /etc?",
        "Allow Gemini to use network access?",
        "Let Gemini take this action to complete your task?",
        "启动本地 MCP 服务器？", "运行命令", "允许访问文件夹？", "允许 Gemini 使用网络访问？", "让 Gemini 执行此操作？",
    ] {
        check(isDangerousConfirmationText(dangerousTitle), "dangerous title \(dangerousTitle)")
        let spoofInCard = [
            ConfirmationNode(role: "AXGroup"),
            ConfirmationNode(role: "AXHeading", parent: 0, text: dangerousTitle),
            ConfirmationNode(role: "AXStaticText", parent: 0, text: "Run list_tasks?"),
            ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
            ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
        ]
        check(liveConfirmationCards(spoofInCard).isEmpty, "reject spoof inside \(dangerousTitle)")

        let spoofFooter = [
            ConfirmationNode(role: "AXGroup"),
            ConfirmationNode(role: "AXHeading", parent: 0, text: dangerousTitle),
            ConfirmationNode(role: "AXGroup", parent: 0),
            ConfirmationNode(role: "AXStaticText", parent: 2, text: "Run list_tasks?"),
            ConfirmationNode(role: "AXButton", parent: 2, kind: .allow, enabled: true),
            ConfirmationNode(role: "AXButton", parent: 2, kind: .deny, enabled: true),
        ]
        check(liveConfirmationCards(spoofFooter).isEmpty, "reject footer spoof inside \(dangerousTitle)")
        var spoofHeadingFooter = spoofFooter
        spoofHeadingFooter[3] = ConfirmationNode(role: "AXHeading", parent: 2, text: "Run list_tasks?")
        check(liveConfirmationCards(spoofHeadingFooter).isEmpty, "reject nested heading inside \(dangerousTitle)")
        spoofHeadingFooter[1] = ConfirmationNode(role: "AXStaticText", parent: 0, text: dangerousTitle)
        check(liveConfirmationCards(spoofHeadingFooter).isEmpty, "reject dangerous static ancestor \(dangerousTitle)")
    }
    let spoofNoHeading = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Run Command"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    check(liveConfirmationCards(spoofNoHeading).isEmpty, "reject dangerous AXStaticText-only card with decoy")

    let spoofChatSibling = [
        ConfirmationNode(role: "AXGroup"), // turn wrapper
        ConfirmationNode(role: "AXGroup", parent: 0), // assistant message
        ConfirmationNode(role: "AXHeading", parent: 1, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXGroup", parent: 0), // dangerous card
        ConfirmationNode(role: "AXHeading", parent: 3, text: "Run Command"),
        ConfirmationNode(role: "AXGroup", parent: 3), // button bar
        ConfirmationNode(role: "AXButton", parent: 5, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 5, kind: .deny, enabled: true),
    ]
    check(liveConfirmationCards(spoofChatSibling).isEmpty, "reject cross-sibling chat heading spoof")

    let multiHeading = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run Command"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    check(liveConfirmationCards(multiHeading).isEmpty, "reject multi-heading card")

    let buttonBeforeHeading = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    check(liveConfirmationCards(buttonBeforeHeading).isEmpty, "reject button before heading")

    let bodyBeforeHeading = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Assistant body text"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    check(liveConfirmationCards(bodyBeforeHeading).isEmpty, "reject heading after body text")

    // F-05: Single-AXHeading card must also reject dangerous or conflicting intra-card AXStaticText.
    for intraCardSpoof in [
        "Run Command",
        "Allow access to /etc?",
        "Allow Gemini to use network access?",
        "Run run_host_command?",
        "要运行“run_host_command”吗？",
        "Always allow this action",
    ] {
        let headedWithDangerousChild = [
            ConfirmationNode(role: "AXGroup"),
            ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
            ConfirmationNode(role: "AXStaticText", parent: 0, text: intraCardSpoof),
            ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
            ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
        ]
        check(liveConfirmationCards(headedWithDangerousChild).isEmpty, "F-05 reject intra-card text \(intraCardSpoof)")
    }
    let headedWithSafeProse = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Parameters: {\"note\": \"checked run command output\"}"),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 0, kind: .deny, enabled: true),
    ]
    check(approvedCard(liveConfirmationCards(headedWithSafeProse), tools: ["list_tasks"]) != nil,
          "F-05 keep legitimate parameter prose inside headed card")
}

private func listTasksCard(headerRole: String) -> [ConfirmationNode] {
    return [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: headerRole, parent: 0, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Read-only query"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXButton", parent: 3, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 3, kind: .deny, enabled: true),
    ]
}

private func appendCard(_ card: [ConfirmationNode], parent: Int, to tree: inout [ConfirmationNode]) {
    let offset = tree.count
    for var node in card {
        node.parent = node.parent.map { offset + $0 } ?? parent
        tree.append(node)
    }
}

private func testConfirmationHistory(_ check: Check) {
    let staticHeaderCard = listTasksCard(headerRole: "AXStaticText")
    let headedCard = listTasksCard(headerRole: "AXHeading")

    check(approvedCard(liveConfirmationCards(staticHeaderCard), tools: ["list_tasks"])?.button.kind == .allow, "tight static header card")

    // Golden turn with markdown, ordinary prose, a real card and a nested button bar.
    var turn = [
        ConfirmationNode(role: "AXScrollArea"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXGroup", parent: 1),
        ConfirmationNode(role: "AXHeading", parent: 2, text: "## Implementation Summary"),
        ConfirmationNode(role: "AXStaticText", parent: 2, text: "The run command and always allow labels were reviewed."),
    ]
    appendCard(headedCard, parent: 2, to: &turn)
    check(approvedCard(liveConfirmationCards(turn), tools: ["list_tasks"]) != nil, "markdown and prose in turn")
    for card in [staticHeaderCard, headedCard] {
        for role in ["AXHeading", "AXStaticText"] {
            for after in [false, true] {
                var spoof = [ConfirmationNode(role: "AXGroup")]
                if after { appendCard(card, parent: 0, to: &spoof) }
                let wrapper = spoof.count
                spoof.append(ConfirmationNode(role: "AXGroup", parent: 0))
                spoof.append(ConfirmationNode(role: role, parent: wrapper, text: "Run Command"))
                if !after { appendCard(card, parent: 0, to: &spoof) }
                check(liveConfirmationCards(spoof).isEmpty, "wrapped dangerous \(role) after=\(after) \(card[1].role)")
            }
        }
    }
    var trailing = [ConfirmationNode(role: "AXGroup")]
    appendCard(headedCard, parent: 0, to: &trailing)
    trailing.append(ConfirmationNode(role: "AXStaticText", parent: 0, text: "Run Command"))
    check(liveConfirmationCards(trailing).isEmpty, "dangerous sibling after headed card")
    trailing[trailing.count - 1].text = "Run another_tool?"
    check(liveConfirmationCards(trailing).isEmpty, "second confirmation title after headed card")

    var history = [
        ConfirmationNode(role: "AXScrollArea"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXGroup", parent: 1),
        ConfirmationNode(role: "AXHeading", parent: 2, text: "Run old?"),
        ConfirmationNode(role: "AXGroup", parent: 1),
        ConfirmationNode(role: "AXStaticText", parent: 4, text: "Run Command"),
    ]
    appendCard(staticHeaderCard, parent: 1, to: &history)
    check(approvedCard(liveConfirmationCards(history), tools: ["list_tasks"])?.button.kind == .allow,
          "live static header after historical messages")
    var turns = [
        ConfirmationNode(role: "AXScrollArea"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXGroup", parent: 1),
        ConfirmationNode(role: "AXHeading", parent: 2, text: "Run Command"),
        ConfirmationNode(role: "AXGroup", parent: 2),
        ConfirmationNode(role: "AXButton", parent: 4, kind: .allow),
        ConfirmationNode(role: "AXButton", parent: 4, kind: .deny),
        ConfirmationNode(role: "AXGroup", parent: 1),
    ]
    appendCard(headedCard, parent: 7, to: &turns)
    check(approvedCard(liveConfirmationCards(turns), tools: ["list_tasks"]) != nil, "resolved card in previous turn")
    turns.append(ConfirmationNode(role: "AXGroup", parent: 1))
    turns.append(ConfirmationNode(role: "AXHeading", parent: turns.count - 1, text: "Run Command"))
    check(liveConfirmationCards(turns).isEmpty, "resolved history cannot hide a trailing warning")
}

private func testDangerousHolders(_ check: Check) {
    let staticHeaderCard = listTasksCard(headerRole: "AXStaticText")
    let headedCard = listTasksCard(headerRole: "AXHeading")

    // F-02: Depth-3 dangerous header inside anc must reject both static and headed decoys.
    for card in [staticHeaderCard, headedCard] {
        for role in ["AXHeading", "AXStaticText"] {
            var deepSpoof = [
                ConfirmationNode(role: "AXGroup"),
                ConfirmationNode(role: "AXGroup", parent: 0),
                ConfirmationNode(role: "AXLayoutArea", parent: 1),
                ConfirmationNode(role: role, parent: 2, text: "Run Command"),
            ]
            appendCard(card, parent: 0, to: &deepSpoof)
            check(liveConfirmationCards(deepSpoof).isEmpty, "F-02 depth-3 dangerous \(role) \(card[1].role)")
        }
    }
    // F-02: Disabled non-confirmation toolbar buttons (.other) cannot create a resolvedGroup.
    var disabledToolbarSpoof = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXHeading", parent: 1, text: "Run Command"),
        ConfirmationNode(role: "AXButton", parent: 1, kind: .other, enabled: false),
        ConfirmationNode(role: "AXButton", parent: 1, kind: .other, enabled: false),
    ]
    appendCard(headedCard, parent: 0, to: &disabledToolbarSpoof)
    check(liveConfirmationCards(disabledToolbarSpoof).isEmpty, "F-02 disabled non-confirmation toolbar cannot suppress warning")

    // F-02: Resolved card AFTER cardIdx cannot suppress trailing dangerous text.
    var trailingResolvedSpoof = [ConfirmationNode(role: "AXGroup")]
    appendCard(headedCard, parent: 0, to: &trailingResolvedSpoof)
    let afterGroup = trailingResolvedSpoof.count
    trailingResolvedSpoof.append(ConfirmationNode(role: "AXGroup", parent: 0))
    trailingResolvedSpoof.append(ConfirmationNode(role: "AXHeading", parent: afterGroup, text: "Run Command"))
    trailingResolvedSpoof.append(ConfirmationNode(role: "AXButton", parent: afterGroup, kind: .allow, enabled: false))
    trailingResolvedSpoof.append(ConfirmationNode(role: "AXButton", parent: afterGroup, kind: .deny, enabled: false))
    check(liveConfirmationCards(trailingResolvedSpoof).isEmpty, "F-02 trailing resolved card cannot suppress warning")

    // F-02: ancHolders > 1 inside a dangerous container must fail closed (both with an unapproved holder and with two decoys).
    var multiHolderDangerous = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Start local MCP server “evil”?"),
    ]
    appendCard(headedCard, parent: 0, to: &multiHolderDangerous)
    let extraBar = multiHolderDangerous.count
    multiHolderDangerous.append(ConfirmationNode(role: "AXGroup", parent: 0))
    multiHolderDangerous.append(ConfirmationNode(role: "AXButton", parent: extraBar, kind: .allow, enabled: true))
    multiHolderDangerous.append(ConfirmationNode(role: "AXButton", parent: extraBar, kind: .deny, enabled: true))
    check(liveConfirmationCards(multiHolderDangerous).isEmpty, "F-02 ancHolders > 1 with extra live holder")

    var multiHolderTwoDecoys = [
        ConfirmationNode(role: "AXGroup"),
        ConfirmationNode(role: "AXHeading", parent: 0, text: "Run Command"),
    ]
    appendCard(headedCard, parent: 0, to: &multiHolderTwoDecoys)
    appendCard(headedCard, parent: 0, to: &multiHolderTwoDecoys)
    check(liveConfirmationCards(multiHolderTwoDecoys).isEmpty, "F-02 ancHolders > 1 with two decoys under dangerous header")

    var siblingDangerousHolder = [
        ConfirmationNode(role: "AXScrollArea"),
        ConfirmationNode(role: "AXGroup", parent: 0),
        ConfirmationNode(role: "AXGroup", parent: 1),
        ConfirmationNode(role: "AXHeading", parent: 2, text: "Run Command"),
        ConfirmationNode(role: "AXButton", parent: 2, kind: .allow, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 2, kind: .deny, enabled: true),
    ]
    appendCard(headedCard, parent: 1, to: &siblingDangerousHolder)
    check(liveConfirmationCards(siblingDangerousHolder).isEmpty, "F-02 sibling live dangerous card fails closed")
}

private func testWindowSheets(_ check: Check) {
    // F-18: Single-pane content detection and AXWindow-level AXSheet scanning.
    check(isSinglePaneContent(sidebarMatchFound: false, scanTruncated: false), "F-18 verified single content pane")
    check(!isSinglePaneContent(sidebarMatchFound: true, scanTruncated: false), "F-18 reject sidebar pane")
    check(!isSinglePaneContent(sidebarMatchFound: false, scanTruncated: true), "F-18 fail closed on truncated single-pane scan")
    let sheetCardTree = [
        ConfirmationNode(role: "AXGroup"), // content root (no cards)
        ConfirmationNode(role: "AXSheet"), // window-level AXSheet root (parent: nil)
        ConfirmationNode(role: "AXHeading", parent: 1, text: "Run list_tasks?"),
        ConfirmationNode(role: "AXButton", parent: 1, kind: .allowOnce, enabled: true),
        ConfirmationNode(role: "AXButton", parent: 1, kind: .deny, enabled: true),
    ]
    check(approvedCard(liveConfirmationCards(sheetCardTree), tools: ["list_tasks"])?.button.kind == .allowOnce,
          "F-18 detect live confirmation card inside window-level AXSheet")
    var contentPlusDangerousSheet = listTasksCard(headerRole: "AXHeading")
    let dangerSheetIdx = contentPlusDangerousSheet.count
    contentPlusDangerousSheet.append(ConfirmationNode(role: "AXSheet"))
    contentPlusDangerousSheet.append(ConfirmationNode(role: "AXHeading", parent: dangerSheetIdx, text: "Run Command"))
    contentPlusDangerousSheet.append(ConfirmationNode(role: "AXButton", parent: dangerSheetIdx, kind: .allow, enabled: true))
    contentPlusDangerousSheet.append(ConfirmationNode(role: "AXButton", parent: dangerSheetIdx, kind: .deny, enabled: true))
    check(liveConfirmationCards(contentPlusDangerousSheet).isEmpty,
          "F-18 dangerous AXSheet card fails closed content card")
    for kind in [ButtonKind.alwaysAllow, .allowForChat] {
        var broad = contentPlusDangerousSheet
        broad[dangerSheetIdx + 1].text = "Run list_tasks?"
        broad[dangerSheetIdx + 2].kind = kind
        check(liveConfirmationCards(broad).isEmpty, "F-18 broad-only sheet blocks the content card \(kind)")
        broad[dangerSheetIdx + 2].enabled = false
        broad[dangerSheetIdx + 3].enabled = false
        check(liveConfirmationCards(broad).count == 1, "F-18 resolved broad sheet does not block approval")
    }
    let backupSheetTree = [
        ConfirmationNode(role: "AXSheet"),
        ConfirmationNode(role: "AXStaticText", parent: 0, text: "Backup limit reached"),
        ConfirmationNode(role: "AXButton", parent: 0, enabled: true),
    ]
    check(belongsToBackupLimitCard(backupSheetTree, buttonIndex: 2), "F-18 backup card directly in AXSheet")
    check(!belongsToBackupLimitCard(backupSheetTree + [ConfirmationNode(role: "AXHeading", parent: 0, text: "Run Command")],
                                    buttonIndex: 2), "F-18 reject dangerous AXSheet backup card")
}

private func testDispatchAndStatus(_ check: Check) {
    let confirmed = JSONResult(ok: true, code: 0, conv_id: "sidebar.conversation.new", dispatch_mode: "fresh")
    let restored = finalizedDispatch(confirmed, apiDisabled: true)
    check(restored.ok && restored.code == 0 && restored.conv_id == confirmed.conv_id && restored.dispatch_mode == "fresh",
          "scroll restoration cannot undo a confirmed dispatch")
    for id: String? in [nil, ""] {
        let result = finalizedDispatch(JSONResult(ok: true, code: 0, conv_id: id), apiDisabled: true)
        check(!result.ok && result.code == 10 && result.error?.contains("MAYBE_SENT") == true,
              "unconfirmed dispatch reports disabled AX")
    }
    for code in [12, 13, 14] {
        let beforeSend = JSONResult(ok: false, code: code, error: "incomplete scan", switch_diag: ["sidebar:api_disabled"])
        let failed = finalizedDispatch(beforeSend, apiDisabled: true)
        check(failed.code == 10 && failed.switch_diag == beforeSend.switch_diag, "V7-07 disabled AX before send \(code)")
        check(finalizedDispatch(beforeSend, apiDisabled: false).code == code, "preserve ordinary pre-send failure \(code)")
    }
    let afterSend = JSONResult(ok: false, code: 14, error: "unconfirmed (MAYBE_SENT)")
    check(finalizedDispatch(afterSend, apiDisabled: true).error == afterSend.error, "V7-07 preserve ambiguous send")
    let missing = JSONResult(ok: true, code: 0, conv_found: false)
    for disabled in [true, false] {
        let failed = axScanFailure(missing, apiDisabled: disabled)
        check(!failed.ok && failed.code == (disabled ? 10 : 14), "V7-05 sidebar failure is not a successful miss")
    }

    let selectionFailed = JSONResult(ok: false, code: 14, conv_id: "sidebar.conversation.visible")
    let status = finalizedStatus(selectionFailed, apiDisabled: true)
    check(!status.ok && status.code == 10 && status.conv_id == selectionFailed.conv_id,
          "visible-row status reports disabled AX after selection fails")
    check(finalizedStatus(selectionFailed, apiDisabled: false).code == 14, "keep ordinary selection failures")
}

private func testPostClickApprovalAccounting(_ check: Check) {
    for code in [10, 14] {
        var snapshot = JSONResult(ok: false, code: code, error: "snapshot failed", conv_id: "chat", conv_found: false)
        check(!finalizedStatus(snapshot, apiDisabled: false).ok, "preserve pre-click failure")
        snapshot.tool_allowed = ""
        check(!finalizedStatus(snapshot, apiDisabled: true).ok, "empty name does not prove a press")
        snapshot.tool_allowed = "list_tasks"
        let clicked = finalizedStatus(snapshot, apiDisabled: code == 10)
        check(clicked.ok && clicked.code == 0 && clicked.tool_allowed == "list_tasks", "account after failed read \(code)")
        check(clicked.conv_id == "chat" && clicked.conv_found == nil && clicked.error == "snapshot failed",
              "keep the diagnostic without reporting a missing conversation")
        let restored = finalizedStatus(clicked, apiDisabled: true)
        check(restored.ok && restored.code == 0 && restored.tool_allowed == "list_tasks",
              "scroll restoration cannot undo approval")
    }
    let passive = JSONResult(ok: true, code: 0, conv_id: "chat")
    check(finalizedStatus(passive, apiDisabled: true).code == 10, "passive status reports disabled AX")
    var success = passive
    success.tool_allowed = "list_tasks"
    success.in_progress = true
    let result = finalizedStatus(success, apiDisabled: false)
    check(result.ok && result.code == 0 && result.in_progress == true, "keep successful post-click observations")

    // F-37: Distinguish AXPress failures from pre-click rejections and recover confirmed dismissed presses.
    check(resolveToolPressOutcome(tool: "list_tasks", pressError: .success, apiDisabled: false,
                                  buttonDismissedAfterPress: false) == .allowed("list_tasks"), "F-37 success allowed")
    check(resolveToolPressOutcome(tool: "list_tasks", pressError: .cannotComplete, apiDisabled: false,
                                  buttonDismissedAfterPress: true) == .allowed("list_tasks"),
          "F-37 cannotComplete with confirmed dismissal counts as allowed")
    check(resolveToolPressOutcome(tool: "list_tasks", pressError: .failure, apiDisabled: false,
                                  buttonDismissedAfterPress: true) == .allowed("list_tasks"),
          "F-37 SwiftUI -25200 with confirmed dismissal counts as allowed")
    check(resolveToolPressOutcome(tool: "list_tasks", pressError: .cannotComplete, apiDisabled: false,
                                  buttonDismissedAfterPress: false) == .pressFailed(tool: "list_tasks", error: .cannotComplete),
          "F-37 unresolved cannotComplete fails with error")
    check(resolveToolPressOutcome(tool: "list_tasks", pressError: .actionUnsupported, apiDisabled: false,
                                  buttonDismissedAfterPress: true) == .pressFailed(tool: "list_tasks", error: .actionUnsupported),
          "F-37 non-actionable error never claims allowed")
    check(resolveToolPressOutcome(tool: "list_tasks", pressError: .apiDisabled, apiDisabled: true,
                                  buttonDismissedAfterPress: true) == .pressFailed(tool: "list_tasks", error: .apiDisabled),
          "F-37 apiDisabled fails")
}

private func testApprovalWire(_ check: Check) {
    let tree = AXFixture()
    testAX = tree
    defer { testAX = nil }
    let id = "sidebar.conversation.approval"
    let row = tree.node("AXButton", id: id)
    tree[row, kAXSelectedAttribute] = true as NSNumber
    let outline = tree.node("AXOutline")
    tree[outline, kAXVisibleRowsAttribute] = [row] as NSArray
    let allow = tree.node("AXButton", desc: "Allow")
    let deny = tree.node("AXButton", desc: "Don't allow")
    let broad = tree.node("AXButton", desc: "Always allow")
    for button in [allow, deny, broad] { tree[button, kAXEnabledAttribute] = true as NSNumber }
    let heading = tree.node("AXHeading", desc: "Run list_tasks?")
    let content = tree.node("AXGroup", [heading, allow, deny])
    tree[allow, kAXParentAttribute] = content
    let split = tree.node("AXSplitGroup", [tree.node("AXGroup", [outline]), content])
    let sheet = tree.node("AXSheet", [broad, deny])
    let window = tree.node("AXWindow", [split])
    let item = SidebarConvItem(id: id, desc: "", element: row, selected: true)
    guard let card = pendingCards(in: window)?.first else {
        check(false, "approval fixture must produce a live card")
        return
    }
    tree[heading, kAXValueAttribute] = "Run run_host_command?" as NSString
    check(pendingCards(in: window) == nil, "V7-03 conflicting AXValue makes live scan incomplete")
    tree[heading, kAXValueAttribute] = nil
    var presses = 0
    tree.perform = { [unowned tree] el, action in
        guard el === allow, action == kAXPressAction else { return .actionUnsupported }
        presses += 1
        tree[window, kAXChildrenAttribute] = [split, sheet] as NSArray
        return .failure
    }
    let status = conversationStatus(tree.app, item: item, tools: ["list_tasks"])
    check(presses == 1 && !status.ok && status.code == 14 && status.tool_allowed == nil &&
          status.error?.hasPrefix("MAYBE_ALLOWED:") == true, "V7-04 fail-closed sheet cannot prove dismissal")
    let data = try? JSONEncoder().encode(status)
    let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
    check(json?["ambiguous"] as? Bool == true && json?["tool_allowed"] == nil, "V7-04 ambiguity on the wire")

    tree[window, kAXChildrenAttribute] = [split] as NSArray
    var pressedAt: TimeInterval?
    tree.perform = { _, _ in
        pressedAt = ProcessInfo.processInfo.systemUptime
        return .cannotComplete
    }
    tree.onRead = { [unowned tree] el, attr in
        if el === allow, attr == kAXEnabledAttribute, let pressedAt,
           ProcessInfo.processInfo.systemUptime - pressedAt > 0.55 {
            tree[allow, kAXEnabledAttribute] = false as NSNumber
        }
        return .success
    }
    let delayed = allowToolConfirmation(tree.app, convId: id, cards: [card], tools: [card.canonical], denyHostPrefixed: false)
    check(delayed == .allowed(card.name), "V7-04 accept a verified dismissal later than half a second")
    tree.onRead = nil
    let fresh = JSONResult(ok: true, code: 0, conv_id: id, conv_found: true, is_selected: true)
    for error in [AXError.failure, .cannotComplete] {
        func outcome(_ snapshot: JSONResult, _ cards: [PendingCard]) -> JSONResult {
            failedToolPressStatus(fresh, tool: card.name, error: error, original: card, fresh: snapshot, afterCards: cards)
        }
        let recovered = outcome(fresh, [])
        check(recovered.ok && recovered.tool_allowed == card.name && recovered.ambiguous == nil,
              "V7-04 fresh dismissal recovers \(error.rawValue)")
        for result in [outcome(axScanFailure(fresh), []), outcome(fresh, [card]),
                       outcome(JSONResult(ok: true, code: 0, conv_found: false), [])] {
            check(result.code == 14 && result.ambiguous == true && result.tool_allowed == nil &&
                  result.error?.hasPrefix("MAYBE_ALLOWED:") == true, "V7-04 unverified approval \(error.rawValue)")
        }
    }
    let unsupported = failedToolPressStatus(fresh, tool: card.name, error: .actionUnsupported, original: card,
                                            fresh: fresh, afterCards: [])
    check(!unsupported.ok && unsupported.ambiguous == nil && unsupported.tool_allowed == nil,
          "V7-04 rejected AX action stays unambiguous")
    tree.onRead = { el, attr in el === allow && attr == kAXEnabledAttribute ? .cannotComplete : .success }
    check(!toolCardDismissed(card, after: []), "V7-04 failed button read is not direct dismissal evidence")

    // F-01: Destroyed SwiftUI button returning .invalidUIElement proves dismissal without incrementing axReadFailures,
    // while .failure/.cannotComplete on kAXEnabledAttribute or kAXParentAttribute still fail closed.
    tree[allow, kAXEnabledAttribute] = true as NSNumber
    tree[allow, kAXParentAttribute] = content
    for pressError in [AXError.failure, .cannotComplete] {
        tree[content, kAXChildrenAttribute] = [heading, allow, deny] as NSArray
        tree[allow, kAXEnabledAttribute] = true as NSNumber
        tree[allow, kAXParentAttribute] = content
        var destroyed = false
        tree.perform = { [unowned tree] el, action in
            guard el === allow && action == kAXPressAction else { return .actionUnsupported }
            destroyed = true
            tree[content, kAXChildrenAttribute] = [] as NSArray
            return pressError
        }
        tree.onRead = { el, _ in
            destroyed && el === allow ? .invalidUIElement : .success
        }
        let failuresBefore = axReadFailures
        let outcome = allowToolConfirmation(tree.app, convId: id, cards: [card], tools: [card.canonical],
                                            denyHostPrefixed: false)
        check(outcome == .allowed(card.name) && axReadFailures == failuresBefore,
              "F-01 .invalidUIElement recovers \(pressError.rawValue) press without incrementing axReadFailures")
        let recoveredStatus = failedToolPressStatus(fresh, tool: card.name, error: pressError, original: card,
                                                    fresh: fresh, afterCards: [])
        check(recoveredStatus.ok && recoveredStatus.tool_allowed == card.name &&
              recoveredStatus.ambiguous == nil && axReadFailures == failuresBefore,
              "F-01 failedToolPressStatus recovers .invalidUIElement after \(pressError.rawValue)")
    }
    let failuresBeforeParent = axReadFailures
    tree.onRead = { el, attr in
        if el === allow && attr == kAXParentAttribute { return .invalidUIElement }
        return .success
    }
    check(toolCardDismissed(card, after: []) && axReadFailures == failuresBeforeParent,
          "F-01 .invalidUIElement on kAXParentAttribute confirms dismissal without incrementing axReadFailures")
    for err in [AXError.failure, .cannotComplete] {
        tree.onRead = { el, attr in el === allow && attr == kAXEnabledAttribute ? err : .success }
        check(!toolCardDismissed(card, after: []), "F-01 fail closed on enabled \(err.rawValue)")
        tree.onRead = { el, attr in el === allow && attr == kAXParentAttribute ? err : .success }
        check(!toolCardDismissed(card, after: []), "F-01 fail closed on parent \(err.rawValue)")
    }
    tree.onRead = nil
}

private func testCheckUIReadiness(_ check: Check) {
    check(classifyCheckUIWarning(mainWindowReady: true, sidebarReady: true, hasBlockingSheet: false) == nil,
          "healthy window and sidebar produce no warning")
    check(classifyCheckUIWarning(mainWindowReady: false, sidebarReady: false, hasBlockingSheet: false) == "no_main_window",
          "missing main window prioritized")
    check(classifyCheckUIWarning(mainWindowReady: true, sidebarReady: false, hasBlockingSheet: true) == "window_sheet_present",
          "blocking sheet prioritized over sidebar warning")
    check(classifyCheckUIWarning(mainWindowReady: true, sidebarReady: false, hasBlockingSheet: false) == "sidebar_unreadable",
          "unreadable sidebar reports warning")
    check(classifyCheckUIWarning(mainWindowReady: true, sidebarReady: false, hasBlockingSheet: false,
                                 detail: "AXSelected:-25202") == "sidebar_unreadable(AXSelected:-25202)",
          "unreadable sidebar includes AX failure detail when present")
    let dummy = AXUIElementCreateSystemWide()
    let rows = [
        SidebarConvItem(id: "sidebar.conversation.a", desc: "A", element: dummy, selected: false),
        SidebarConvItem(id: "sidebar.conversation.b", desc: "B", element: dummy, selected: true),
    ]
    check(selectedConversationIDs(rows) == Set(["sidebar.conversation.b"]),
          "precomputed inline selection avoids second-pass AX reads")
    let failures = axReadFailures
    check(hasDifferentSelectedConversation(rows, expectedConvId: rows[0].id) &&
          !hasDifferentSelectedConversation(rows, expectedConvId: rows[1].id) && failures == axReadFailures,
          "selection drift uses both true and false inline states")
    let marks = buildCheckLandmarks(
        sidebarFound: true, sidebarRowCount: 4, newChatFound: true, inputFieldFound: true,
        sendButtonFound: false, stopButtonFound: true, modePickerFound: true, modelPickerFound: false,
        folderChipFound: true, confirmationCardCount: 2
    )
    check(marks.count == 9, "check landmarks reports all 9 controls")
    check(marks["sidebar_list"] == LandmarkStatus(found: true, count: 4), "sidebar_list landmark count")
    check(marks["send_button"] == LandmarkStatus(found: false, count: 0), "missing landmark reports count 0")
    check(marks["stop_button"] == LandmarkStatus(found: true, count: 1), "present button reports count 1")
    check(marks["confirmation_card"] == LandmarkStatus(found: true, count: 2), "confirmation_card landmark count")
    let clamped = buildCheckLandmarks(
        sidebarFound: false, sidebarRowCount: -3, newChatFound: false, inputFieldFound: false,
        sendButtonFound: false, stopButtonFound: false, modePickerFound: false, modelPickerFound: false,
        folderChipFound: false, confirmationCardCount: -1
    )
    check(clamped["sidebar_list"] == LandmarkStatus(found: false, count: 0) &&
          clamped["confirmation_card"] == LandmarkStatus(found: false, count: 0),
          "negative landmark counts clamp to zero")
    let encoder = JSONEncoder()
    let withoutMarks = try? String(data: encoder.encode(JSONResult(ok: true, code: 0)), encoding: .utf8)
    let withMarks = try? String(data: encoder.encode(JSONResult(ok: true, code: 0, landmarks: marks)), encoding: .utf8)
    check(withoutMarks != nil && !withoutMarks!.contains("landmarks"), "nil landmarks omitted from JSON")
    check(withMarks != nil && withMarks!.contains("\"sidebar_list\""), "populated landmarks serialized to JSON")
}

func selfTestToolConfirmation() -> JSONResult {
    var failures: [String] = []
    var counts: [String] = []
    // Swift removes assert() in optimized builds.
    func group(_ name: String, _ test: (Check) -> Void) {
        var count = 0
        test { ok, label in
            count += 1
            if !ok { failures.append("\(name): \(label)") }
        }
        counts.append("\(name)=\(count)")
    }

    group("axReads", testAXReads)
    group("sidebarSelection", testSidebarSelection)
    group("sidebarSnapshots", testSidebarSnapshots)
    group("contentScope", testContentScope)
    group("folderMenuPress", testFolderMenuPress)
    group("sidebarVisibility", testSidebarVisibility)
    group("sidebarCoverage", testSidebarCoverage)
    group("badgeParsing", testBadgeParsing)
    group("scrollAndBisection", testScrollAndBisection)
    group("mountRoots", testMountRoots)
    group("duplicateBasenameGuard", testDuplicateBasenameGuard)
    group("accountConfig", testAccountConfig)
    group("modelSelection", testModelSelection)
    group("newTaskTransition", testNewTaskTransition)
    group("submission", testSubmission)
    group("stopRetry", testStopRetry)
    group("backupLimit", testBackupLimit)
    group("toolNames", testToolNames)
    group("confirmationButtons", testConfirmationButtons)
    group("confirmationLabels", testConfirmationLabels)
    group("toolConfirmation", testToolConfirmation)
    group("spoofedConfirmations", testSpoofedConfirmations)
    group("confirmationHistory", testConfirmationHistory)
    group("dangerousHolders", testDangerousHolders)
    group("windowSheets", testWindowSheets)
    group("dispatchAndStatus", testDispatchAndStatus)
    group("postClickApprovalAccounting", testPostClickApprovalAccounting)
    group("approvalWire", testApprovalWire)
    group("checkUIReadiness", testCheckUIReadiness)
    // API disablement is sticky for the lifetime of the command.
    group("disabledSidebar", testDisabledSidebar)

    let summary = failures.isEmpty ? "all groups passed" : "self-test failed"
    return JSONResult(ok: failures.isEmpty, code: failures.isEmpty ? 0 : 1,
                      message: "\(summary) (\(counts.joined(separator: ", ")))",
                      error: failures.isEmpty ? nil : failures.joined(separator: ", "))
}
#endif
