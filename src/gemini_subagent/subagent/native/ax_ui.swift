import Cocoa
import ApplicationServices
import Foundation

// MARK: - Sidebar & Conversation Selection

struct SidebarConvItem {
    var id: String
    var desc: String
    var element: AXUIElement
    var selected: Bool = false
}

func findSplitGroupPanes(_ mw: AXUIElement) -> [AXUIElement] {
    // AXSplitGroup 子节点为 [Sidebar AXGroup, AXSplitter, Content AXGroup]；
    // 过滤掉 AXSplitter，避免把分割线误当成内容区容器（否则 ?? mw 兜底不生效且 stop_button 检测恒为 false）。
    guard let split = searchOutsideOutline(mw, maxDepth: 4, matches: { _, role in role == "AXSplitGroup" }).match else {
        return []
    }
    return axChildren(split).filter { axString($0, kAXRoleAttribute) != "AXSplitter" }
}

private func isSidebarMarker(_ el: AXUIElement) -> Bool {
    return axString(el, kAXRoleAttribute) == "AXOutline" ||
           axString(el, kAXIdentifierAttribute) == "sidebar_toggle"
}

func isSinglePaneContent(sidebarMatchFound: Bool, scanTruncated: Bool) -> Bool {
    return !sidebarMatchFound && !scanTruncated
}

private func sidebarContainer(from panes: [AXUIElement]) -> AXUIElement? {
    if panes.count >= 2 { return panes[0] }
    if let first = panes.first,
       axSearch(first, maxDepth: 4, pred: isSidebarMarker).match != nil {
        return first
    }
    return nil
}

func findSidebarContainer(_ mw: AXUIElement) -> AXUIElement? {
    return sidebarContainer(from: findSplitGroupPanes(mw))
}

func findContentContainer(_ mw: AXUIElement) -> AXUIElement? {
    let panes = findSplitGroupPanes(mw)
    if panes.count >= 2 { return panes.last }
    if let only = panes.first {
        let scan = axSearch(only, maxDepth: 4, pred: isSidebarMarker)
        if isSinglePaneContent(sidebarMatchFound: scan.match != nil, scanTruncated: scan.truncated) {
            return only
        }
    }
    return nil
}

func windowSheetChildren(_ mw: AXUIElement) -> [AXUIElement] {
    return axChildren(mw).filter { axString($0, kAXRoleAttribute) == "AXSheet" }
}

func sidebarScope(_ mw: AXUIElement) -> (root: AXUIElement, depth: Int) {
    if let sidebar = findSidebarContainer(mw) { return (sidebar, 12) }
    return (mw, 16)
}

func sidebarScanRoots(visibleRows: [AXUIElement]?, fallback: (root: AXUIElement, depth: Int),
                      readFailed: Bool, apiDisabled: Bool) -> (roots: [AXUIElement], depth: Int)? {
    guard !apiDisabled, !readFailed else { return nil }
    if let rows = visibleRows, !rows.isEmpty { return (rows, 6) }
    return ([fallback.root], fallback.depth)
}

private func sidebarScanRoots(_ mw: AXUIElement, scope: (root: AXUIElement, depth: Int)? = nil) -> (roots: [AXUIElement], depth: Int)? {
    let failures = axReadFailures
    let resolvedScope = scope ?? sidebarScope(mw)
    guard !axApiDisabled, failures == axReadFailures else { return nil }
    // Stop at the outline before AXChildren snapshots its virtualized, off-screen rows.
    var outline: AXUIElement?
    let truncated = walkAX(resolvedScope.root, maxDepth: resolvedScope.depth) { node, _ in
        let role = axString(node, kAXRoleAttribute)
        guard failures == axReadFailures else { return .stop }
        if role == "AXOutline" {
            outline = node
            return .stop
        }
        return role == "AXButton" ? .skipChildren : .descend
    }
    guard !truncated else { return nil }
    let visibleRows = outline.flatMap { axAttr($0, kAXVisibleRowsAttribute) as? [AXUIElement] }
    return sidebarScanRoots(visibleRows: visibleRows, fallback: resolvedScope,
                            readFailed: failures != axReadFailures, apiDisabled: axApiDisabled)
}

func listSidebarConversations(_ mw: AXUIElement, matching convId: String? = nil) -> [SidebarConvItem]? {
    return withAXFailureTracking {
        let failures = axReadFailures
        guard let (roots, depthLimit) = sidebarScanRoots(mw) else { return nil }
        var items: [SidebarConvItem] = []
        for root in roots {
            var row: AXUIElement?
            let truncated = walkAX(root, maxDepth: depthLimit) { node, depth in
                guard failures == axReadFailures else { return .stop }
                let role = axString(node, kAXRoleAttribute)
                guard failures == axReadFailures else { return .stop }
                if depth == 0 && role == "AXRow" { row = node }
                guard role == "AXButton" else { return .descend }
                let id = axString(node, kAXIdentifierAttribute)
                guard failures == axReadFailures else { return .stop }
                guard id.hasPrefix("sidebar.conversation."), convId == nil || id == convId else { return .skipChildren }
                let desc = axString(node, kAXDescriptionAttribute)
                guard failures == axReadFailures else { return .stop }
                // Read only matching rows while live. A negative row alone cannot rule
                // out a selected AXCell or AXGroup between the row and a nested button.
                let rowSelected = row.flatMap { axBool($0, kAXSelectedAttribute) }
                guard failures == axReadFailures else { return .stop }
                let knownSelection = depth == 1 || rowSelected == true ? rowSelected : nil
                let state = isElementOrRowSelected(node, rowSelected: knownSelection)
                guard failures == axReadFailures else { return .stop }
                let sel = state.btnSelected || state.btnValueSelected || state.parentRowSelected
                items.append(SidebarConvItem(id: id, desc: desc, element: node, selected: sel))
                return convId == nil ? .skipChildren : .stop
            }
            guard !truncated, failures == axReadFailures else { return nil }
            if convId != nil && !items.isEmpty { break }
        }
        return items
    }
}

func selectedConversationIDs(_ items: [SidebarConvItem]) -> Set<String>? {
    guard !items.isEmpty, !axApiDisabled else { return nil }
    return Set(items.filter(\.selected).map(\.id))
}

func findSidebarConversationById(_ mw: AXUIElement, convId: String) -> SidebarConvItem? {
    guard convId.hasPrefix("sidebar.conversation.") else { return nil }
    return listSidebarConversations(mw, matching: convId)?.first
}

enum SidebarVisibility { case visible, collapsed, unreadable }

func sidebarVisibility(_ mw: AXUIElement) -> SidebarVisibility {
    return withAXFailureTracking {
        let failures = axReadFailures
        let panes = findSplitGroupPanes(mw)
        let sidebar = sidebarContainer(from: panes)
        guard !axApiDisabled, failures == axReadFailures else { return .unreadable }
        let scope = sidebar.map { ($0, 12) } ?? (mw, 16)
        guard let (roots, depth) = sidebarScanRoots(mw, scope: scope) else { return .unreadable }
        for root in roots {
            let row = searchOutsideOutline(root, maxDepth: depth) { el, role in
                role == "AXButton" && axString(el, kAXIdentifierAttribute).hasPrefix("sidebar.conversation.")
            }
            if row.truncated { return .unreadable }
            if row.match != nil { return .visible }
        }
        let outline = searchOutsideOutline(sidebar ?? mw, maxDepth: sidebar == nil ? 14 : 10) { el, role in
            role == "AXOutline" && (axFrame(el).map { $0.width > 1 } ?? true)
        }
        guard !outline.truncated, failures == axReadFailures else { return .unreadable }
        if outline.match != nil { return .visible }
        if let sidebar, panes.count >= 2, axFrame(sidebar).map({ $0.width > 1 }) ?? true {
            let area = searchOutsideOutline(sidebar, maxDepth: 8) { _, role in role == "AXScrollArea" }
            guard !area.truncated, failures == axReadFailures else { return .unreadable }
            if area.match != nil { return .visible }
        }
        return axApiDisabled || failures != axReadFailures ? .unreadable : .collapsed
    }
}

func readVisibleSidebarState(_ mw: AXUIElement) -> (rows: [SidebarConvItem], selected: Set<String>)? {
    return withAXFailureTracking {
        let failures = axReadFailures
        guard let rows = listSidebarConversations(mw) else { return nil }
        if rows.isEmpty {
            guard sidebarVisibility(mw) == .visible, !axApiDisabled, failures == axReadFailures else { return nil }
            return ([], [])
        }
        guard let selected = selectedConversationIDs(rows), !axApiDisabled, failures == axReadFailures else {
            return nil
        }
        return (rows, selected)
    }
}

// Retry only the read at the current scroll position. Never merge part of a failed
// attempt into the set of pre-existing conversations or their selection.
func readSidebarWithRetry<T>(_ axApp: AXUIElement, maxAttempts: Int = 3, retryDelayUs: UInt32 = 120_000,
                             getWindow: (AXUIElement) -> AXUIElement? = getMainWindow,
                             read: (AXUIElement) -> T?) -> (window: AXUIElement, state: T)? {
    var detail: String?
    for attempt in 0..<maxAttempts {
        guard !axApiDisabled else { break }
        if attempt > 0 { usleep(retryDelayUs) }
        let outcome: (window: AXUIElement, state: T)? = withAXFailureTracking {
            let failures = axReadFailures
            guard let window = getWindow(axApp), !axApiDisabled, failures == axReadFailures,
                  let state = read(window), !axApiDisabled, failures == axReadFailures else {
                return nil
            }
            return (window, state)
        }
        if let outcome { return outcome }
        detail = lastAxReadFailureDetail ?? detail
    }
    if let detail { lastAxReadFailureDetail = detail }
    return nil
}

func ensureSidebarVisibleDetailed(_ axApp: AXUIElement) -> (ok: Bool, reason: String?) {
    var reason = "no_main_window"
    guard let (mw, visibility) = readSidebarWithRetry(axApp, read: { window -> SidebarVisibility? in
        reason = "sidebar_unreadable"
        let state = sidebarVisibility(window)
        return state == .unreadable ? nil : state
    }) else { return (false, axApiDisabled ? "api_disabled" : reason) }
    guard visibility == .collapsed else { return (true, nil) }
    let scan = searchOutsideOutline(mw, maxDepth: 10) { el, _ in axString(el, kAXIdentifierAttribute) == "sidebar_toggle" }
    guard let toggle = scan.match, !axApiDisabled else {
        return (false, axApiDisabled ? "api_disabled" : "sidebar_toggle_missing")
    }
    let press = axPress(toggle)
    guard isToleratedSidebarPressError(press) else {
        return (false, axApiDisabled ? "api_disabled" : "sidebar_toggle_press:\(press.rawValue)")
    }
    let opened = waitUntil(timeoutSec: kSidebarToggleTimeoutSec, intervalMs: 80) {
        guard let w = getMainWindow(axApp) else { return false }
        return sidebarVisibility(w) == .visible
    }
    if opened { return (true, nil) }
    return (false, axApiDisabled ? "api_disabled" : (press == .success ? "sidebar_toggle_timeout" : "sidebar_toggle_press:\(press.rawValue)"))
}

func ensureSidebarVisible(_ axApp: AXUIElement) -> Bool {
    return ensureSidebarVisibleDetailed(axApp).ok
}

enum SidebarBadgeStatus: Equatable {
    case busy
    case needsAttention
    case ready
    case none
}

/// Parses Gemini.app's comma-delimited sidebar accessibility suffix (`'%1$@, %2$@'` / `'“%1$@”，%2$@'`),
/// stripping known trailing metadata suffixes (Pinned / On this Mac / Task) from right to left so
/// conversation titles containing words like "running" or "in progress" are never misclassified.
func parseSidebarBadgeStatus(_ desc: String) -> SidebarBadgeStatus {
    let segments = desc.split(whereSeparator: { $0 == "," || $0 == "，" })
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
    guard segments.count >= 2 else { return .none }
    let trailingMetadata: Set<String> = [
        "",
        "pinned", "已置顶", "置顶",
        "on this mac", "在此 mac 上", "在这台 mac 上", "此 mac 上",
        "task", "任务",
        "unread", "未读",
        "selected", "已选中",
    ]
    var idx = segments.count - 1
    while idx >= 1 {
        let token = segments[idx].lowercased()
        switch token {
        case "in progress", "进行中":
            return .busy
        case "needs attention", "需要注意":
            return .needsAttention
        case "ready", "准备就绪", "completed", "done", "已完成":
            return .ready
        default:
            if trailingMetadata.contains(token) {
                idx -= 1
                continue
            }
            return .none
        }
    }
    return .none
}

func isSidebarItemNeedsAttention(_ desc: String) -> Bool {
    return parseSidebarBadgeStatus(desc) == .needsAttention
}

func isSidebarItemBusy(_ desc: String) -> Bool {
    return parseSidebarBadgeStatus(desc) == .busy
}

func isSidebarItemBusyOrNeedsAttention(_ desc: String) -> Bool {
    let status = parseSidebarBadgeStatus(desc)
    return status == .busy || status == .needsAttention
}

func parseAXDouble(_ raw: AnyObject?) -> Double? {
    guard let raw = raw else { return nil }
    if let n = raw as? NSNumber { return n.doubleValue }
    if let d = raw as? Double { return d }
    if let s = raw as? String, let d = Double(s) { return d }
    return nil
}

func axDouble(_ el: AXUIElement, _ name: String) -> Double? {
    return parseAXDouble(axAttr(el, name))
}

func axParent(_ el: AXUIElement) -> AXUIElement? {
    return asAXUIElement(axAttr(el, kAXParentAttribute))
}

func isElementOrRowSelected(_ btn: AXUIElement, rowSelected: Bool? = nil) -> (btnSelected: Bool, btnValueSelected: Bool, parentRowSelected: Bool) {
    let btnSel = (axBool(btn, kAXSelectedAttribute) == true)
    let valRaw = axAttr(btn, kAXValueAttribute)
    let valSel = (parseAXBool(valRaw) == true) || ((valRaw as? String) == "1")
    if let rowSelected { return (btnSel, valSel, rowSelected) }
    var rowSel = false
    var cur: AXUIElement? = btn
    for _ in 0..<3 {
        guard let parent = cur.flatMap({ axParent($0) }) else { break }
        let role = axString(parent, kAXRoleAttribute)
        if role == "AXRow" || role == "AXCell" || role == "AXGroup" {
            if axBool(parent, kAXSelectedAttribute) == true {
                rowSel = true
                break
            }
        }
        if role == "AXOutline" || role == "AXScrollArea" { break }
        cur = parent
    }
    return (btnSel, valSel, rowSel)
}

func selectedWindow(_ axApp: AXUIElement, convId: String) -> AXUIElement? {
    guard let w = getMainWindow(axApp),
          let current = findSidebarConversationById(w, convId: convId),
          current.selected else { return nil }
    return w
}

struct ContentPaneFingerprint {
    var contentScoped: Bool
    var signature: [String]
    var firstTextElement: AXUIElement?
    var hasStop: Bool
}

func contentSignature(_ texts: [String]) -> [String] {
    // The opening template is often shared. Keep the latest messages as well.
    return (texts.prefix(12) + texts.dropFirst(12).suffix(12)).map { String($0.prefix(240)) }
}

func contentPaneFingerprint(_ mw: AXUIElement, matching before: ContentPaneFingerprint? = nil) -> ContentPaneFingerprint? {
    return withAXFailureTracking {
        let failures = axReadFailures
        let content = findContentContainer(mw)
        guard !axApiDisabled, failures == axReadFailures else { return nil }
        // Sidebar and toolbar text must never count as a change of conversation.
        if let before, before.contentScoped != (content != nil) { return nil }
        let root = content ?? mw
        var texts: [String] = []
        var firstEl: AXUIElement?
        var hasStop = false
        let truncated = walkAX(root, maxDepth: kDefaultMaxAXDepth) { el, _ in
            let role = axString(el, kAXRoleAttribute)
            if role == "AXOutline" { return .skipChildren }
            if role == "AXButton", axString(el, kAXIdentifierAttribute) == "stop_button" { hasStop = true }
            if role == "AXHeading" || role == "AXStaticText" {
                for key in [kAXTitleAttribute, kAXValueAttribute, kAXDescriptionAttribute] {
                    let text = axString(el, key)
                    if text.isEmpty { continue }
                    if firstEl == nil { firstEl = el }
                    texts.append(text)
                    break
                }
            }
            return .descend
        }
        guard !truncated else { return nil }
        // A window title can follow the sidebar before the content pane swaps.
        return ContentPaneFingerprint(contentScoped: content != nil, signature: contentSignature(texts),
                                      firstTextElement: firstEl, hasStop: hasStop)
    }
}

func hasDifferentSelectedConversation(_ items: [SidebarConvItem], expectedConvId: String) -> Bool {
    return items.contains { $0.id != expectedConvId && $0.selected }
}

private func hasDifferentSelectedConversation(_ axApp: AXUIElement, expectedConvId: String) -> Bool {
    guard let snapshot = readSidebarWithRetry(axApp, read: { listSidebarConversations($0) }) else { return true }
    return hasDifferentSelectedConversation(snapshot.state, expectedConvId: expectedConvId)
}

func shouldBreakOnContentChange(
    beforeEmpty: Bool,
    curEmpty: Bool,
    curHasStop: Bool,
    consecutiveEmpty: inout Int,
    lastEmptyHasStop: inout Bool?
) -> Bool {
    if !beforeEmpty && curEmpty {
        if lastEmptyHasStop == curHasStop {
            consecutiveEmpty += 1
        } else {
            consecutiveEmpty = 1
            lastEmptyHasStop = curHasStop
        }
        return consecutiveEmpty >= 2
    }
    consecutiveEmpty = 0
    lastEmptyHasStop = nil
    return true
}

typealias SelectConversationOutcome = (window: AXUIElement?, reason: String?)

func isRetryableStaleSidebarPressError(_ err: AXError) -> Bool {
    return err == .attributeUnsupported || err == .invalidUIElement
}

func isToleratedSidebarPressError(_ err: AXError) -> Bool {
    // macOS 26 SwiftUI sidebar AXButtons can execute AXPress and switch selection
    // while returning kAXErrorFailure (-25200). Authoritative selection + DOM settle
    // verification runs immediately below.
    return err == .success || err == .failure
}

func selectConversationDetailed(_ axApp: AXUIElement, item: SidebarConvItem, readOnly: Bool = false) -> SelectConversationOutcome {
    func failed(_ reason: String) -> SelectConversationOutcome {
        (nil, axApiDisabled ? "api_disabled" : reason)
    }

    // Scrolling can recycle item.element. Read selection inline from a fresh row.
    guard let initial = readSidebarWithRetry(axApp, read: { window -> Bool? in
        findSidebarConversationById(window, convId: item.id)?.selected
    }) else { return failed("selection_unreadable") }
    if !initial.state {
        let beforeWindow = initial.window
        let beforeFP = contentPaneFingerprint(beforeWindow)
        guard readOnly || beforeFP != nil else {
            if let detail = lastAxReadFailureDetail { return failed("before_fp_incomplete:\(detail)") }
            return failed("before_fp_truncated")
        }
        // A card can become disabled without changing its title or the first text element.
        // Capture that evidence once, before pressing the sidebar row.
        let wasActive = beforeFP?.hasStop == true ||
            (!readOnly && pendingCards(in: beforeWindow)?.isEmpty != true)
        // SwiftUI can recycle the sidebar row while we inspect the content pane.
        guard let target = readSidebarWithRetry(axApp, read: {
            findSidebarConversationById($0, convId: item.id)?.element
        }) else { return failed("selection_unreadable") }
        var press = axPress(target.state)
        if isRetryableStaleSidebarPressError(press) && !axApiDisabled {
            usleep(80_000)
            if let wNow = getMainWindow(axApp), let fresh = findSidebarConversationById(wNow, convId: item.id) {
                press = fresh.selected ? .success : axPress(fresh.element)
            }
        }
        guard isToleratedSidebarPressError(press) else { return failed("ax_press_failed:\(press.rawValue)") }
        guard waitUntil(timeoutSec: kConvSwitchTimeoutSec, intervalMs: 60, {
            selectedWindow(axApp, convId: item.id) != nil
        }) else {
            return failed(press == .success ? "selection_wait_timeout" : "ax_press_failed:\(press.rawValue)")
        }

        let settleStart = ProcessInfo.processInfo.systemUptime
        let maxDomWaitSec = 1.5
        let sameContentFloorSec = 0.6
        var consecutiveEmpty = 0
        var lastEmptyHasStop: Bool? = nil
        // Sample the pane less often than the sidebar. Always take a final sample
        // at the deadline before considering an unchanged pane.
        while true {
            let elapsed = ProcessInfo.processInfo.systemUptime - settleStart
            guard let w = selectedWindow(axApp, convId: item.id) else {
                consecutiveEmpty = 0
                lastEmptyHasStop = nil
                guard !axApiDisabled,
                      !hasDifferentSelectedConversation(axApp, expectedConvId: item.id),
                      elapsed < maxDomWaitSec else { return failed("selection_lost") }
                let interval = elapsed < sameContentFloorSec ? 0.15 : 0.3
                let remaining = maxDomWaitSec - (ProcessInfo.processInfo.systemUptime - settleStart)
                if remaining > 0 { usleep(UInt32(min(interval, remaining) * 1_000_000)) }
                continue
            }
            if let before = beforeFP, let curFP = contentPaneFingerprint(w, matching: before) {
                let sigChanged = curFP.signature != before.signature || curFP.hasStop != before.hasStop
                let elChanged: Bool
                if let a = before.firstTextElement, let b = curFP.firstTextElement {
                    elChanged = !CFEqual(a, b)
                } else {
                    elChanged = (before.firstTextElement == nil) != (curFP.firstTextElement == nil)
                }
                if sigChanged || elChanged {
                    if shouldBreakOnContentChange(
                        beforeEmpty: before.signature.isEmpty,
                        curEmpty: curFP.signature.isEmpty,
                        curHasStop: curFP.hasStop,
                        consecutiveEmpty: &consecutiveEmpty,
                        lastEmptyHasStop: &lastEmptyHasStop
                    ) {
                        usleep(80_000)
                        break
                    }
                    if elapsed >= maxDomWaitSec {
                        if readOnly { break }
                        return failed("dom_settle_empty_timeout")
                    }
                } else {
                    consecutiveEmpty = 0
                    lastEmptyHasStop = nil
                    if elapsed >= maxDomWaitSec {
                        if readOnly { break }
                        // A selected sidebar row alone cannot authorize actions on a stale active pane.
                        guard !wasActive, pendingCards(in: w)?.isEmpty == true else {
                            return failed("dom_settle_stale_active")
                        }
                        guard before.signature.isEmpty && curFP.signature.isEmpty else {
                            return failed("dom_settle_unchanged")
                        }
                        break
                    }
                }
            } else {
                consecutiveEmpty = 0
                lastEmptyHasStop = nil
                if elapsed >= maxDomWaitSec {
                    guard !axApiDisabled, readOnly else {
                        return failed("dom_settle_fp_incomplete:\(lastAxReadFailureDetail ?? "truncated")")
                    }
                    break
                }
            }
            guard !axApiDisabled else { return (nil, "api_disabled") }
            let interval = elapsed < sameContentFloorSec ? 0.15 : 0.3
            let remaining = maxDomWaitSec - (ProcessInfo.processInfo.systemUptime - settleStart)
            if remaining > 0 { usleep(UInt32(min(interval, remaining) * 1_000_000)) }
        }
    } else {
        return (initial.window, nil)
    }
    guard let window = selectedWindow(axApp, convId: item.id), !axApiDisabled else {
        return failed("final_not_selected")
    }
    return (window, nil)
}

func selectConversation(_ axApp: AXUIElement, item: SidebarConvItem, readOnly: Bool = false) -> AXUIElement? {
    selectConversationDetailed(axApp, item: item, readOnly: readOnly).window
}

func findSidebarScrollArea(_ mw: AXUIElement) -> AXUIElement? {
    if let sidebar = findSidebarContainer(mw) {
        if let area = searchOutsideOutline(sidebar, maxDepth: 6, matches: { _, role in role == "AXScrollArea" }).match {
            return area
        }
    }
    return searchOutsideOutline(mw, maxDepth: 14) { el, role in
        guard role == "AXScrollArea" else { return false }
        return axFind(el, maxDepth: 4, pred: { axString($0, kAXRoleAttribute) == "AXOutline" }) != nil
    }.match
}

func findSidebarVerticalScrollBar(_ mw: AXUIElement) -> AXUIElement? {
    guard let area = findSidebarScrollArea(mw) else { return nil }
    if let sb = asAXUIElement(axAttr(area, kAXVerticalScrollBarAttribute)) {
        return sb
    }
    return searchOutsideOutline(area, maxDepth: 3) { el, role in
        role == "AXScrollBar" && axString(el, kAXOrientationAttribute) == "AXVerticalOrientation"
    }.match
}

let kSidebarScrollTopEpsilon = 0.005

func isSidebarAtTop(_ position: Double?) -> Bool {
    guard let position else { return false }
    return position >= 0 && position <= kSidebarScrollTopEpsilon
}

// Converge to the top of a virtualized NSOutlineView/SwiftUI List: a single AXValue=0 jump from
// the bottom can bounce to a non-zero offset as upper rows re-estimate their heights.
func convergeSidebarToTop(
    initialPos: Double?,
    hasScrollBar: () -> Bool,
    setTop: () -> Bool,
    readPos: () -> Double?,
    maxAttempts: Int = 6,
    settle: () -> Void = {}
) -> (ok: Bool, scrolled: Bool, lastPos: Double?, detail: String?) {
    guard let start = initialPos else {
        return hasScrollBar()
            ? (false, false, nil, "scroll_pos_nil_with_bar")
            : (true, false, nil, nil)
    }
    if isSidebarAtTop(start) {
        return (true, false, start, nil)
    }
    var scrolled = false
    var lastPos: Double? = start
    for attempt in 1...max(1, maxAttempts) {
        guard setTop() else {
            return (false, scrolled, lastPos, "set_top_failed@\(attempt)")
        }
        scrolled = true
        settle()
        let pos = readPos()
        lastPos = pos
        if isSidebarAtTop(pos) {
            return (true, scrolled, pos, nil)
        }
        if pos == nil && !hasScrollBar() {
            return (true, scrolled, nil, nil)
        }
    }
    let posStr = lastPos.map { String(format: "%.4f", $0) } ?? "nil"
    return (false, scrolled, lastPos, "pos=\(posStr)")
}

func readSidebarScrollPos(_ mw: AXUIElement) -> Double? {
    guard let sb = findSidebarVerticalScrollBar(mw) else { return nil }
    return axDouble(sb, kAXValueAttribute)
}

@discardableResult
func setSidebarScrollPos(_ mw: AXUIElement, value: Double) -> Bool {
    guard !axApiDisabled, let sb = findSidebarVerticalScrollBar(mw) else { return false }
    let clamped = min(1.0, max(0.0, value))
    return axSetValue(sb, NSNumber(value: clamped)) == .success
}

struct SidebarScrollSearchResult {
    var item: SidebarConvItem?
    var scrolled = false
    var scrollBefore: Double?
    var complete = false
}

// Start at the top. Only advance the covered interval when adjacent viewports
// overlap. A nil sample stops the search (match or AX failure).
@discardableResult
func scanSidebarPositions(_ visit: (Double) -> Set<String>?) -> Bool {
    guard var previous = visit(0), !previous.isEmpty else { return false }
    var covered = 0.0
    var step = 0.125
    for _ in 1..<kSidebarMaxScrollSteps {
        let target = min(1.0, covered + step)
        guard target > covered, let visible = visit(target), !visible.isEmpty else { return false }
        if previous.isDisjoint(with: visible) {
            step = (target - covered) / 2
            continue
        }
        if target == 1 { return true }
        covered = target
        previous = visible
    }
    return false
}

func findSidebarConversationWithScroll(_ axApp: AXUIElement,
                                       find: ([SidebarConvItem]) -> SidebarConvItem?) -> SidebarScrollSearchResult {
    var result = SidebarScrollSearchResult()
    guard let (window, items) = readSidebarWithRetry(axApp, read: { listSidebarConversations($0) }) else { return result }
    if let direct = find(items) {
        result.item = direct
        result.complete = true
        return result
    }
    let failures = axReadFailures
    let position = readSidebarScrollPos(window)
    guard position.map({ (0...1).contains($0) }) ?? (findSidebarVerticalScrollBar(window) == nil),
          !axApiDisabled, failures == axReadFailures else { return result }
    result.scrollBefore = position
    func scrollAndRead(_ target: Double) -> (window: AXUIElement, state: [SidebarConvItem])? {
        guard let w = getMainWindow(axApp), setSidebarScrollPos(w, value: target) else { return nil }
        result.scrolled = true
        usleep(kSidebarScrollSettleUs)
        return readSidebarWithRetry(axApp, read: { listSidebarConversations($0) })
    }
    var top = (window: window, state: items)
    if let position, !isSidebarAtTop(position) {
        guard let sample = scrollAndRead(0) else { return result }
        top = sample
    }
    if top.state.isEmpty {
        guard items.isEmpty else { return result }
        let reads = axReadFailures
        result.complete = (!result.scrolled || isSidebarAtTop(readSidebarScrollPos(top.window))) &&
            sidebarVisibility(top.window) == .visible && !axApiDisabled && reads == axReadFailures
        return result
    }
    guard position != nil else {
        result.complete = true
        return result
    }
    let covered = scanSidebarPositions { target in
        if target == 0 && !result.scrolled { return Set(items.map(\.id)) }
        guard let rows = target == 0 ? top.state : scrollAndRead(target)?.state else { return nil }
        if let found = find(rows) {
            _ = axPerformAction(found.element, "AXScrollToVisible")
            guard !axApiDisabled else { return nil }
            result.item = found
            return nil
        }
        return Set(rows.map(\.id))
    }
    result.complete = covered || result.item != nil
    return result
}

func restoreSidebarScrollPosition(_ axApp: AXUIElement, scrollBefore: Double?, didScroll: Bool) {
    guard didScroll, let orig = scrollBefore, let mw = getMainWindow(axApp) else { return }
    if setSidebarScrollPos(mw, value: orig) {
        usleep(kSidebarScrollRestoreUs)
    }
}

// MARK: - New Task & Folder Menu

func freshPaneIsIdle(priorIDs: Set<String>, selected: Set<String>, hasStop: Bool?) -> Bool {
    return selected.count <= 1 && selected.isDisjoint(with: priorIDs) && hasStop == false
}

func newTaskTransitioned(priorIDs: Set<String>, selected: Set<String>, before: [String],
                         current: [String], hasStop: Bool?,
                         requireContentChange: Bool = true) -> Bool {
    return freshPaneIsIdle(priorIDs: priorIDs, selected: selected, hasStop: hasStop) &&
        (!requireContentChange || current.isEmpty || current != before)
}

typealias StartNewTaskOutcome = (ok: Bool, reason: String?)

func newTaskTransitionFailureReason(
    priorIDs: Set<String>,
    selected: Set<String>,
    before: [String],
    current: [String],
    hasStop: Bool?,
    requireContentChange: Bool
) -> String? {
    if newTaskTransitioned(priorIDs: priorIDs, selected: selected, before: before,
                           current: current, hasStop: hasStop,
                           requireContentChange: requireContentChange) {
        return nil
    }
    if hasStop == true { return "pane_busy" }
    if hasStop == nil { return "stop_scan_incomplete" }
    if selected.count > 1 { return "ambiguous_selection" }
    if !selected.isDisjoint(with: priorIDs) { return "prior_still_selected" }
    return "content_unchanged"
}

func shouldWaitForTaskModeSwitch(
    taskBtnPress: AXError?,
    taskBtnVerified: Bool,
    menuItemEnabled: Bool?,
    menuItemPress: AXError?
) -> Bool {
    if taskBtnPress == .success || taskBtnVerified { return true }
    if menuItemEnabled != false, let press = menuItemPress, isToleratedSidebarPressError(press) {
        return true
    }
    return taskBtnPress == .failure
}

func findNewChatButton(_ mw: AXUIElement) -> AXUIElement? {
    return searchOutsideOutline(mw, maxDepth: 12) { el, role in
        guard role == "AXButton", !axString(el, kAXIdentifierAttribute).hasPrefix("sidebar.conversation.") else {
            return false
        }
        let d = axString(el, kAXDescriptionAttribute)
        return d == "发起新对话" || d == "New chat" || d == "New Chat"
    }.match
}

func folderSelectionCleared(_ window: AXUIElement) -> Bool {
    let remove = findRemoveFolderButton(window)
    return !remove.truncated && remove.match == nil && findFolderButton(window) != nil
}

func startNewTask(_ axApp: AXUIElement, priorIDs: Set<String>,
                  priorSelection: Set<String> = []) -> StartNewTaskOutcome {
    guard let (mw, initialState) = readSidebarWithRetry(axApp, read: readVisibleSidebarState) else {
        return (false, axApiDisabled ? "api_disabled" : "before_sidebar:\(lastAxReadFailureDetail ?? "unreadable")")
    }
    guard let before = contentPaneFingerprint(mw) else {
        return (false, axApiDisabled ? "api_disabled" : "before_fp:\(lastAxReadFailureDetail ?? "truncated")")
    }
    // New Chat can leave the same non-empty text on an already-unsent welcome or task draft.
    let requireChange = !priorSelection.isEmpty || !initialState.selected.isEmpty || before.hasStop
    let previous = priorIDs.union(initialState.selected)
    var lastTransitionReason = "not_polled"
    func transitionedWindow() -> AXUIElement? {
        guard let w = getMainWindow(axApp) else {
            lastTransitionReason = "no_window"
            return nil
        }
        guard let state = readVisibleSidebarState(w) else {
            lastTransitionReason = "sidebar:\(lastAxReadFailureDetail ?? "unreadable")"
            return nil
        }
        guard let pane = contentPaneFingerprint(w, matching: before) else {
            lastTransitionReason = "fp:\(lastAxReadFailureDetail ?? "truncated")"
            return nil
        }
        if let reason = newTaskTransitionFailureReason(
            priorIDs: previous, selected: state.selected, before: before.signature,
            current: pane.signature, hasStop: pane.hasStop, requireContentChange: requireChange
        ) {
            lastTransitionReason = reason
            return nil
        }
        return w
    }

    var triggered = false
    var sawDisabledNewChat = false
    var triggerDiagParts: [String] = []
    if let mb = asAXUIElement(axAttr(axApp, kAXMenuBarAttribute)) {
        let titles = Set(["发起新对话", "New Chat", "New chat"])
        if let item = axFind(mb, maxDepth: 4, pred: { titles.contains(axString($0, kAXTitleAttribute)) }) {
            if axBool(item, kAXEnabledAttribute) == false {
                sawDisabledNewChat = true
                triggerDiagParts.append("menu_disabled")
            } else {
                let press = axPress(item)
                if press == .success {
                    triggered = true
                } else if press == .failure {
                    // SwiftUI menu actions can succeed while returning kAXErrorFailure (-25200).
                    // Verify briefly before falling back to the New Chat button.
                    triggerDiagParts.append("menu_press_tolerated:\(press.rawValue)")
                    if waitUntil(timeoutSec: 0.4, intervalMs: 80, { transitionedWindow() != nil }) {
                        triggered = true
                    }
                } else {
                    triggerDiagParts.append("menu_press:\(press.rawValue)")
                }
            }
        } else {
            triggerDiagParts.append("menu_item_missing")
        }
    } else {
        triggerDiagParts.append("menubar_missing")
    }
    if !triggered {
        if let btn = findNewChatButton(mw) {
            if axBool(btn, kAXEnabledAttribute) == false {
                sawDisabledNewChat = true
                triggerDiagParts.append("btn_disabled")
            } else {
                let press = axPress(btn)
                if isToleratedSidebarPressError(press) {
                    triggered = true
                    if press != .success {
                        triggerDiagParts.append("btn_press_tolerated:\(press.rawValue)")
                    }
                } else {
                    triggerDiagParts.append("btn_press:\(press.rawValue)")
                }
            }
        } else {
            triggerDiagParts.append("btn_missing")
        }
    }
    if !triggered && triggerDiagParts.contains("menu_press_tolerated:-25200") {
        // Still allow state verification in waitUntil when menu -25200 was the only available trigger.
        triggered = true
    }
    if !triggered && (requireChange || !sawDisabledNewChat) {
        let diag = triggerDiagParts.isEmpty ? "unknown" : triggerDiagParts.joined(separator: ",")
        return (false, axApiDisabled ? "api_disabled" : "new_chat_trigger:\(diag)")
    }

    // The previous pane can already be in Task mode when New Chat is pressed.
    var curWin: AXUIElement? = nil
    var curInTaskMode = false
    guard waitUntil(timeoutSec: kWindowAppearTimeoutSec, {
        guard let w = transitionedWindow() else { return false }
        if isInTaskMode(w) {
            curWin = w
            curInTaskMode = true
            return true
        }
        if findTaskModeButton(w) != nil {
            curWin = w
            curInTaskMode = false
            return true
        }
        lastTransitionReason = "awaiting_mode_control"
        return false
    }), let transitioned = curWin else {
        let prefix = triggerDiagParts.isEmpty ? "" : "\(triggerDiagParts.joined(separator: ","));"
        return (false, axApiDisabled ? "api_disabled" : "new_chat_wait:\(prefix)\(lastTransitionReason)")
    }

    var taskWindow = transitioned
    if !curInTaskMode {
        var taskBtnPress: AXError? = nil
        var taskBtnVerified = false
        var menuItemEnabled: Bool? = nil
        var menuItemPress: AXError? = nil
        var switchDiagParts: [String] = []
        var verifiedTaskWin: AXUIElement? = nil
        if let taskBtn = findTaskModeButton(transitioned) {
            let press = axPress(taskBtn)
            taskBtnPress = press
            if press == .failure {
                // SwiftUI buttons can switch to Task mode while returning kAXErrorFailure (-25200).
                // Verify briefly before falling back to the menu bar Switch to Task item.
                switchDiagParts.append("task_btn_tolerated:\(press.rawValue)")
                if waitUntil(timeoutSec: 0.4, intervalMs: 80, {
                    guard let w = transitionedWindow(), isInTaskMode(w) else { return false }
                    verifiedTaskWin = w
                    return true
                }) {
                    taskBtnVerified = true
                }
            } else if press != .success {
                switchDiagParts.append("task_btn:\(press.rawValue)")
            }
        } else {
            switchDiagParts.append("task_btn_missing")
        }
        if taskBtnPress != .success && !taskBtnVerified {
            if let mb = asAXUIElement(axAttr(axApp, kAXMenuBarAttribute)),
               let swItem = axFind(mb, maxDepth: 4, pred: {
                   let t = axString($0, kAXTitleAttribute)
                   return t == "切换到任务" || t.lowercased().contains("switch to task")
               }) {
                let enabled = axBool(swItem, kAXEnabledAttribute)
                menuItemEnabled = enabled
                if enabled == false {
                    switchDiagParts.append("switch_menu_disabled")
                } else {
                    let press = axPress(swItem)
                    menuItemPress = press
                    if isToleratedSidebarPressError(press) {
                        if press != .success {
                            switchDiagParts.append("switch_menu_tolerated:\(press.rawValue)")
                        }
                    } else {
                        switchDiagParts.append("switch_menu:\(press.rawValue)")
                    }
                }
            } else {
                switchDiagParts.append("switch_menu_missing")
            }
        }
        guard shouldWaitForTaskModeSwitch(
            taskBtnPress: taskBtnPress,
            taskBtnVerified: taskBtnVerified,
            menuItemEnabled: menuItemEnabled,
            menuItemPress: menuItemPress
        ) else {
            return (false, axApiDisabled ? "api_disabled" : "task_mode_trigger:\(switchDiagParts.joined(separator: ","))")
        }
        if let verified = verifiedTaskWin {
            taskWindow = verified
        } else {
            let switched = waitUntil(timeoutSec: kModeSwitchTimeoutSec, intervalMs: 80) {
                guard let w = transitionedWindow() else { return false }
                guard isInTaskMode(w) else {
                    lastTransitionReason = "not_in_task_mode"
                    return false
                }
                verifiedTaskWin = w
                return true
            }
            guard switched, let w = verifiedTaskWin else {
                let prefix = switchDiagParts.isEmpty ? "" : "\(switchDiagParts.joined(separator: ","));"
                return (false, axApiDisabled ? "api_disabled" : "task_mode_wait:\(prefix)\(lastTransitionReason)")
            }
            taskWindow = w
        }
    }

    var removeCheck = findRemoveFolderButton(taskWindow)
    if removeCheck.truncated {
        let recovered = waitUntil(timeoutSec: 1.0, intervalMs: 60) {
            guard let w = transitionedWindow() else { return false }
            let check = findRemoveFolderButton(w)
            guard !check.truncated else { return false }
            removeCheck = check
            return true
        }
        guard recovered else {
            return (false, axApiDisabled ? "api_disabled" : "remove_folder_scan:\(lastAxReadFailureDetail ?? "truncated")")
        }
    }
    if let button = removeCheck.match {
        let press = axPress(button)
        guard isToleratedSidebarPressError(press) else {
            return (false, axApiDisabled ? "api_disabled" : "remove_folder_press:\(press.rawValue)")
        }
        let cleared = waitUntil(timeoutSec: 2.0, intervalMs: 60) {
            guard let current = transitionedWindow() else { return false }
            return folderSelectionCleared(current)
        }
        if !cleared {
            return (false, axApiDisabled ? "api_disabled" : "remove_folder_wait_timeout")
        }
    }
    return (true, nil)
}

// MARK: - Model Selector Helpers (Zero-Popup via AXMenuBar Next Model)

func findModelSelectorButton(_ window: AXUIElement) -> AXUIElement? {
    let matchById: (AXUIElement, String) -> Bool = { el, _ in
        axString(el, kAXIdentifierAttribute) == "tab_stop_model_selector"
    }
    let matchByLabel: (AXUIElement, String) -> Bool = { el, role in
        guard role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton" else { return false }
        let desc = axString(el, kAXDescriptionAttribute).lowercased()
        let help = axString(el, kAXHelpAttribute).lowercased()
        return desc.contains("选择模型") || desc.contains("choose model") || desc.contains("select model") ||
            help.contains("下一个模型") || help.contains("next model")
    }
    return findInContent(window, preferred: matchById, fallback: matchByLabel)
}

func parseModelNameFromLabel(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty { return "" }
    let suffixes = [
        "，选择模型", ", 选择模型",
        "，Choose model", ", Choose model",
        "，Select model", ", Select model",
        "选择模型", "Choose model", "Select model",
    ]
    for s in suffixes {
        if let r = trimmed.range(of: s, options: [.caseInsensitive]) {
            let head = String(trimmed[..<r.lowerBound]).trimmingCharacters(in: CharacterSet(charactersIn: " ,，\t\n"))
            if !head.isEmpty { return head }
            let tail = String(trimmed[r.upperBound...]).trimmingCharacters(in: CharacterSet(charactersIn: " ,，\t\n"))
            if tail.isEmpty { return "" }
        }
    }
    return trimmed
}

func parseModelNameFromSelector(_ btn: AXUIElement) -> String {
    for attr in [kAXDescriptionAttribute, kAXTitleAttribute, kAXValueAttribute] {
        let parsed = parseModelNameFromLabel(axString(btn, attr))
        if !parsed.isEmpty { return parsed }
    }
    return ""
}

func readCurrentModelName(_ axApp: AXUIElement) -> String? {
    guard let mw = getMainWindow(axApp), let btn = findModelSelectorButton(mw) else { return nil }
    let name = parseModelNameFromSelector(btn)
    return name.isEmpty ? nil : name
}

func modelMatches(_ actual: String, target: String) -> Bool {
    let a = actual.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let t = target.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if a.isEmpty || t.isEmpty { return false }
    return a == t || a.contains(t)
}

func findNextModelMenuItem(_ axApp: AXUIElement) -> AXUIElement? {
    guard let menuBar = asAXUIElement(axAttr(axApp, kAXMenuBarAttribute)) else {
        return nil
    }
    return axFind(menuBar, maxDepth: 6, pred: { el in
        let t = axString(el, kAXTitleAttribute)
        return t == "下一个模型" || t == "Next Model"
    })
}

func pressNextModelAndWait(_ axApp: AXUIElement, nextItem: AXUIElement, prevModel: String) -> String {
    guard isToleratedSidebarPressError(axPress(nextItem)) else { return prevModel }
    let deadline = ProcessInfo.processInfo.systemUptime + 1.5
    while !axApiDisabled && ProcessInfo.processInfo.systemUptime < deadline {
        usleep(40_000)
        if let now = readCurrentModelName(axApp), !now.isEmpty, now != prevModel { return now }
    }
    return prevModel
}

enum ModelSelectionPreflight: Equatable {
    case keepCurrent(String)
    case unreadable
    case cycleFrom(String)
}

func modelSelectionPreflight(currentModel: String?, targetModel: String) -> ModelSelectionPreflight {
    let target = targetModel.trimmingCharacters(in: .whitespacesAndNewlines)
    let startModel = (currentModel ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    if target.isEmpty {
        return .keepCurrent(startModel)
    }
    if startModel.isEmpty {
        return .unreadable
    }
    if modelMatches(startModel, target: target) {
        return .keepCurrent(startModel)
    }
    return .cycleFrom(startModel)
}

func selectModelIfNeeded(
    _ axApp: AXUIElement,
    targetModel: String
) -> String? {
    let target = targetModel.trimmingCharacters(in: .whitespacesAndNewlines)
    let startModel: String
    let currentModel = target.isEmpty ? nil : readCurrentModelName(axApp)
    switch modelSelectionPreflight(currentModel: currentModel, targetModel: target) {
    case .keepCurrent:
        return nil
    case .unreadable:
        return "无法读取当前模型选择器"
    case .cycleFrom(let current):
        startModel = current
    }
    guard let nextItem = findNextModelMenuItem(axApp) else {
        return "未在 Gemini 菜单栏找到「下一个模型 / Next Model」菜单项"
    }
    var available = [startModel]
    var seen = Set(available)
    var cur = startModel
    for _ in 0..<8 {
        let nxt = pressNextModelAndWait(axApp, nextItem: nextItem, prevModel: cur)
        guard !nxt.isEmpty, nxt != cur else { break }
        cur = nxt
        guard seen.insert(nxt).inserted else { break }
        available.append(nxt)
        if modelMatches(nxt, target: target) {
            return nil
        }
    }
    // A stalled press can still leave the selector on an intermediate model.
    if cur != startModel && !startModel.isEmpty && !axApiDisabled {
        var restoring: Set<String> = []
        for _ in 0..<8 {
            guard cur != startModel, restoring.insert(cur).inserted else { break }
            let nxt = pressNextModelAndWait(axApp, nextItem: nextItem, prevModel: cur)
            guard !nxt.isEmpty, nxt != cur else { break }
            cur = nxt
        }
    }
    let avail = available.joined(separator: ", ")
    return "当前模式/账号无法切换到模型「\(target)」，当前可切换模型：\(avail)"
}

// The menu runs a nested event loop, so the initial AXPress must not block item selection.
func mountConnectedFolder(_ axApp: AXUIElement, mount: String, roots: [String]? = nil) -> String? {
    let authorizedRoots = roots ?? readAuthorizedConnectedFolders()
    guard let mw = getMainWindow(axApp), let folderBtn = findFolderButton(mw) else {
        return "未在任务模式界面找到文件夹按钮"
    }
    let sem = DispatchSemaphore(value: 0)
    DispatchQueue.global(qos: .userInteractive).async {
        AXUIElementSetMessagingTimeout(folderBtn, kFolderMenuPressTimeoutSec)
        _ = AXUIElementPerformAction(folderBtn, kAXPressAction as CFString)
        sem.signal()
    }

    defer { _ = sem.wait(timeout: .now() + kMenuCloseWaitSec) }
    var menu: AXUIElement?
    var item: AXUIElement?
    _ = waitUntil(timeoutSec: kFolderMenuAppearTimeoutSec, intervalMs: kMenuPollIntervalMs) {
        guard let w = getMainWindow(axApp),
              let m = searchOutsideOutline(w, maxDepth: 15, matches: { _, role in role == "AXMenu" }).match
        else { return false }
        menu = m
        item = axFind(m, maxDepth: 8) {
            guard axString($0, kAXRoleAttribute) == "AXMenuItem" else { return false }
            let path = axString($0, kAXValueAttribute)
            return !path.isEmpty && canonicalPath(path) == mount
        }
        return item != nil
    }
    return selectFolderMenuItem(item, menu: menu, mount: mount) {
        waitUntil(timeoutSec: 3, intervalMs: 60) {
            guard let w = getMainWindow(axApp) else { return false }
            return hasExactFolderChip(w, mount: mount, roots: authorizedRoots) == true
        }
    }
}

func selectFolderMenuItem(_ item: AXUIElement?, menu: AXUIElement?, mount: String, waitForChip: () -> Bool) -> String? {
    guard let selected = item, isToleratedSidebarPressError(axPress(selected)) else {
        if let menu { axCancel(menu) }
        return "未能在文件夹菜单选择已连接目录 \(mount)"
    }
    let ready = waitForChip()
    if !ready, let menu { axCancel(menu) }
    return ready ? nil : "界面未确认已挂载 \(mount)"
}

// MARK: - Background Backup Limit Prompt Dismissal

private func isContinueLabel(_ text: String) -> Bool {
    return text == "继续" || text == "Continue"
}

func hasContinueLabels(id: String, title: String, desc: String, value: String, help: String,
                       children: [ButtonText] = []) -> Bool {
    let labels = [title, desc, value] + children.flatMap { [$0.title, $0.value, $0.desc] }
    let visible = labels.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
    guard !visible.isEmpty, visible.allSatisfy(isContinueLabel),
          !id.hasPrefix("tab_stop_") || isContinueLabel(String(id.dropFirst("tab_stop_".count))) else { return false }
    // Help can describe the action but cannot supply or contradict its visible label.
    let conflicts = #"\b(?:allow|deny|disallow|cancel|abort|decline|reject|refuse|delete|remove|discard|stop|run|execute|approve|grant|send|never|not|don't)\b|允许|拒绝|取消|中止|删除|移除|丢弃|停止|运行|执行|授权|发送|不要|不继续"#
    return ([help] + children.map(\.help)).allSatisfy { hint in
        let text = hint.replacingOccurrences(of: "’", with: "'").lowercased()
        return !isDangerousConfirmationText(text) &&
               text.range(of: conflicts, options: .regularExpression) == nil &&
               classifyConfirmationButton(id: "", title: text, desc: "") == .other
    }
}

func isContinueActionButton(_ el: AXUIElement) -> Bool {
    guard axString(el, kAXRoleAttribute) == "AXButton", axBool(el, kAXEnabledAttribute) == true else { return false }
    let failures = axReadFailures
    var remaining = kMaxAXNodes
    guard let children = buttonChildLabels(el, remaining: &remaining) else { return false }
    return hasContinueLabels(id: axString(el, kAXIdentifierAttribute), title: axString(el, kAXTitleAttribute),
                             desc: axString(el, kAXDescriptionAttribute), value: axString(el, kAXValueAttribute),
                             help: axString(el, kAXHelpAttribute), children: children) &&
           !axApiDisabled && failures == axReadFailures
}

private let kMaxBackupBannerTextLength = 400
private let kMaxBackupCardTotalTextLength = 800
private let kBackupLimitEnglishPattern = #"\b(?:backup can't be completed|backup limit|failed backups|continue without a backup)\b"#

func textIndicatesBackupLimit(_ text: String) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty, trimmed.count <= kMaxBackupBannerTextLength else { return false }
    guard !trimmed.contains("```"),
          trimmed.split(whereSeparator: \.isNewline).count <= 4 else { return false }
    let lower = trimmed.replacingOccurrences(of: "’", with: "'").lowercased()
    if lower.range(of: kBackupLimitEnglishPattern, options: .regularExpression) != nil {
        return true
    }
    if trimmed.contains("无法完成备份") ||
       trimmed.contains("备份上限") ||
       trimmed.contains("备份失败") ||
       trimmed.contains("不备份继续") {
        return true
    }
    return false
}

// The button's visible Continue label is verified separately. Only its nearest
// three group ancestors and shallow sibling subtrees can supply the prompt.
func belongsToBackupLimitCard(_ nodes: [ConfirmationNode], buttonIndex: Int) -> Bool {
    guard nodes.indices.contains(buttonIndex), nodes[buttonIndex].role == "AXButton",
          nodes[buttonIndex].enabled else { return false }
    let children = Dictionary(grouping: nodes.indices) { nodes[$0].parent }
    var branch = buttonIndex
    for _ in 0..<3 {
        guard let group = nodes[branch].parent,
              nodes[group].role == "AXGroup" || nodes[group].role == "AXSheet" else { return false }
        var hasBackup = false
        var totalTextLength = 0
        func inspect(_ index: Int, depth: Int) -> Bool {
            let node = nodes[index]
            let trimmed = node.text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard depth <= 2,
                  ["AXGroup", "AXSheet", "AXLayoutArea", "AXHeading", "AXStaticText", "AXImage", "AXLink"].contains(node.role),
                  trimmed.count <= kMaxBackupBannerTextLength,
                  !isDangerousConfirmationText(node.text),
                  !node.text.split(separator: "\n").contains(where: { extractConfirmationToolName(String($0)) != nil })
            else { return false }
            totalTextLength += trimmed.count
            guard totalTextLength <= kMaxBackupCardTotalTextLength else { return false }
            if textIndicatesBackupLimit(node.text) { hasBackup = true }
            for child in children[index] ?? [] where child != branch {
                if !inspect(child, depth: depth + 1) { return false }
            }
            return true
        }
        guard inspect(group, depth: -1) else { return false }
        if hasBackup { return true }
        branch = group
    }
    return false
}

private func belongsToBackupLimitCard(_ button: AXUIElement) -> Bool {
    let failures = axReadFailures
    var nodes = [ConfirmationNode(role: "AXButton", enabled: true)]
    var branch = button
    var branchIndex = 0
    func snapshot(_ el: AXUIElement, parent: Int?, depth: Int) -> Bool {
        guard depth <= 2, nodes.count < 128 else { return false }
        let role = axString(el, kAXRoleAttribute)
        var labels: [String] = []
        for attr in [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute, kAXHelpAttribute] {
            let s = axString(el, attr).trimmingCharacters(in: .whitespacesAndNewlines)
            if !s.isEmpty && !labels.contains(s) { labels.append(s) }
        }
        let index = nodes.count
        nodes.append(ConfirmationNode(role: role, parent: parent, text: labels.joined(separator: "\n")))
        let children = axChildren(el)
        if depth == -1 && !children.contains(where: { CFEqual($0, branch) }) { return false }
        for child in children where !CFEqual(child, branch) {
            guard snapshot(child, parent: index, depth: depth + 1) else { return false }
        }
        return true
    }
    for _ in 0..<3 {
        guard let group = axParent(branch) else { return false }
        let groupRole = axString(group, kAXRoleAttribute)
        guard groupRole == "AXGroup" || groupRole == "AXSheet" else { return false }
        let index = nodes.count
        guard snapshot(group, parent: nil, depth: -1), !axApiDisabled, failures == axReadFailures else { return false }
        nodes[branchIndex].parent = index
        if nodes[index...].contains(where: { textIndicatesBackupLimit($0.text) }) {
            return belongsToBackupLimitCard(nodes, buttonIndex: 0)
        }
        branchIndex = index
        branch = group
    }
    return false
}

func findBackupLimitContinueButton(_ mw: AXUIElement) -> (match: AXUIElement?, truncated: Bool) {
    return withAXFailureTracking {
        let failures = axReadFailures
        let content = findContentContainer(mw)
        let roots = content.map { [$0] + windowSheetChildren(mw) } ?? [mw]
        guard !axApiDisabled, failures == axReadFailures else { return (nil, true) }
        for root in roots {
            let scan = searchOutsideOutline(root, maxDepth: kDefaultMaxAXDepth) { el, role in
                role == "AXButton" && isContinueActionButton(el) && belongsToBackupLimitCard(el)
            }
            if scan.match != nil || scan.truncated { return scan }
        }
        return (nil, false)
    }
}

func performBackupLimitDismissal(
    discover: () -> Bool,
    revalidateBeforePress: () -> Bool,
    press: () -> AXError,
    waitDismissed: () -> Bool
) -> Bool {
    guard discover(), revalidateBeforePress() else { return false }
    let result = press()
    guard isToleratedSidebarPressError(result) else { return false }
    return waitDismissed() || result == .success
}

func dismissBackupLimitCardIfPresent(_ axApp: AXUIElement, waitTimeoutSec: Double = 0.0, convId: String? = nil) -> Bool {
    func targetWindow() -> AXUIElement? {
        if let id = convId {
            return selectedWindow(axApp, convId: id)
        }
        return getMainWindow(axApp)
    }
    var targetBtn: AXUIElement? = nil
    return performBackupLimitDismissal(
        discover: {
            if waitTimeoutSec > 0 {
                _ = waitUntil(timeoutSec: waitTimeoutSec, intervalMs: kDefaultPollIntervalMs) {
                    guard let w = targetWindow() else { return false }
                    if let btn = findBackupLimitContinueButton(w).match {
                        targetBtn = btn
                        return true
                    }
                    return false
                }
            } else if let w = targetWindow() {
                targetBtn = findBackupLimitContinueButton(w).match
            }
            return targetBtn != nil
        },
        revalidateBeforePress: {
            guard let btn = targetBtn,
                  let w = targetWindow(),
                  let freshBtn = findBackupLimitContinueButton(w).match,
                  CFEqual(freshBtn, btn),
                  targetWindow() != nil else { return false }
            return true
        },
        press: {
            guard let btn = targetBtn else { return .invalidUIElement }
            return axPress(btn)
        },
        waitDismissed: {
            waitUntil(timeoutSec: kBackupPromptDismissWaitSec, intervalMs: kDefaultPollIntervalMs) {
                let failures = axReadFailures
                guard let w = targetWindow(), failures == axReadFailures else { return false }
                let scan = findBackupLimitContinueButton(w)
                return !scan.truncated && scan.match == nil
            }
        }
    )
}

// MARK: - Background Prompt Input & Send

enum SubmissionState { case submitted, unchanged, unknown }

func submissionState(hasStop: Bool?, draft: String?, prompt: String) -> SubmissionState {
    let trimmedDraft = draft?.trimmingCharacters(in: .whitespacesAndNewlines)
    if hasStop == true || trimmedDraft?.isEmpty == true { return .submitted }
    if hasStop == false && trimmedDraft == prompt.trimmingCharacters(in: .whitespacesAndNewlines) { return .unchanged }
    return .unknown
}

func composerIsReady(enabled: Bool?, draft: String?) -> Bool {
    // SwiftUI AXTextArea may omit kAXEnabledAttribute when interactive; reject only explicit false.
    return enabled != false && draft == ""
}

func readyComposer(_ window: AXUIElement) -> AXUIElement? {
    let failures = axReadFailures
    guard let area = findComposerTextArea(window),
          composerIsReady(enabled: axBool(area, kAXEnabledAttribute),
                          draft: axAttr(area, kAXValueAttribute) as? String),
          !axApiDisabled,
          failures == axReadFailures else { return nil }
    return area
}

func isFreshPrePressStateValid(
    sameComposer: Bool,
    hasStop: Bool?,
    sameSendButton: Bool,
    sendEnabled: Bool?,
    readFailed: Bool,
    apiDisabled: Bool
) -> Bool {
    return sameComposer && hasStop == false && sameSendButton && sendEnabled == true && !readFailed && !apiDisabled
}

private let unconfirmedSendPress = "发送按钮操作失败（MAYBE_SENT）"

func shouldVerifySendPress(_ error: AXError, apiDisabled: Bool) -> Bool {
    return !apiDisabled && (error == .success || error == .failure || error == .cannotComplete)
}

func finishQuickSubmission(_ state: SubmissionState, pressError: AXError = .success,
                           clearDraftIfUnchanged: () -> Void) -> (ok: Bool, error: String?) {
    if pressError != .success && state != .submitted { return (false, unconfirmedSendPress) }
    switch state {
    case .submitted: return (true, nil)
    case .unchanged:
        clearDraftIfUnchanged()
        return (false, "点击发送未生效，未出现停止按钮且草稿未变化")
    case .unknown: return (false, "无法确认任务是否已发送（MAYBE_SENT），为避免重复发送不再重试")
    }
}

func inputAndSendPromptBackground(_ axApp: AXUIElement, composer ta: AXUIElement, prompt: String,
                                  convId: String? = nil, skipPostWait: Bool = false,
                                  prePressCheck: ((AXUIElement) -> Bool)? = nil) -> (ok: Bool, error: String?) {
    let expectedDraft = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    func clearDraftIfUnchanged() {
        guard let wNow = getMainWindow(axApp), let taNow = findComposerTextArea(wNow) else { return }
        if let id = convId {
            guard selectedWindow(axApp, convId: id) != nil else { return }
        } else if !CFEqual(ta, taNow) {
            return
        }
        let cur = axString(taNow, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
        if cur == expectedDraft {
            _ = axSetValue(taNow, "" as CFTypeRef)
        }
    }

    var writeOk = false
    for _ in 0..<2 {
        let err = axSetValue(ta, prompt as CFTypeRef)
        if axApiDisabled { break }
        usleep(180_000)
        let readback = axString(ta, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
        if err == .success && readback == expectedDraft {
            writeOk = true
            break
        }
        usleep(150_000)
    }
    if !writeOk {
        clearDraftIfUnchanged()
        return (false, "后台通过 AXValue 向 Gemini 任务输入框写入提示词失败")
    }

    let hasSend = waitUntil(timeoutSec: kSendEnableTimeoutSec, intervalMs: 60) {
        guard let w = getMainWindow(axApp),
              let sb = findSendButton(w) else {
            return false
        }
        return axBool(sb, kAXEnabledAttribute) ?? false
    }

    guard hasSend,
          let w = getMainWindow(axApp),
          let sendBtn = findSendButton(w) else {
        clearDraftIfUnchanged()
        return (false, "未找到可用的发送按钮(send_button)")
    }

    func currentSubmission() -> SubmissionState {
        let window: AXUIElement?
        if let id = convId {
            window = selectedWindow(axApp, convId: id)
        } else {
            window = getMainWindow(axApp)
        }
        guard let window else { return .unknown }
        let hasStop = hasStopButton(window)
        if hasStop == true { return .submitted }
        let failures = axReadFailures
        let draft = findComposerTextArea(window).flatMap { axAttr($0, kAXValueAttribute) as? String }
        if axApiDisabled || failures != axReadFailures { return .unknown }
        return submissionState(hasStop: hasStop, draft: draft, prompt: prompt)
    }

    func verifySubmitted(timeout: Double) -> Bool {
        return waitUntil(timeoutSec: timeout, intervalMs: 100) { currentSubmission() == .submitted }
    }

    let prePressFailures = axReadFailures
    let freshWin: AXUIElement?
    if let id = convId {
        freshWin = selectedWindow(axApp, convId: id)
    } else {
        freshWin = getMainWindow(axApp)
    }
    let freshTa = freshWin.flatMap(findComposerTextArea)
    let freshStop = freshWin.flatMap(hasStopButton)
    let freshSend = freshWin.flatMap(findSendButton)
    let sendEnabled = freshSend.flatMap { axBool($0, kAXEnabledAttribute) }
    guard let freshWin,
          isFreshPrePressStateValid(
              sameComposer: freshTa.map { CFEqual(ta, $0) } == true,
              hasStop: freshStop,
              sameSendButton: freshSend.map { CFEqual(sendBtn, $0) } == true,
              sendEnabled: sendEnabled,
              readFailed: prePressFailures != axReadFailures,
              apiDisabled: axApiDisabled
          ),
          convId != nil || (prePressCheck?(freshWin) ?? true),
          !axApiDisabled,
          prePressFailures == axReadFailures else {
        clearDraftIfUnchanged()
        return (false, convId != nil ? "目标会话或发送状态已变化，取消发送" : "新对话发送前状态已变化，取消发送")
    }
    // SwiftUI may have submitted despite the AX error. Verify without pressing again.
    let pressErr = axPress(sendBtn)
    guard shouldVerifySendPress(pressErr, apiDisabled: axApiDisabled) else {
        return (false, unconfirmedSendPress)
    }
    if skipPostWait {
        usleep(kSkipPostWaitSettleUs)
        func dismissBackup() -> Bool {
            return dismissBackupLimitCardIfPresent(axApp, convId: convId)
        }
        _ = dismissBackup()
        if verifySubmitted(timeout: kSkipPostWaitQuickVerifySec) { return (true, nil) }
        if dismissBackup() {
            if verifySubmitted(timeout: kSkipPostWaitQuickVerifySec) { return (true, nil) }
        }
        return finishQuickSubmission(currentSubmission(), pressError: pressErr, clearDraftIfUnchanged: clearDraftIfUnchanged)
    }

    usleep(400_000)
    let backupSkipped = dismissBackupLimitCardIfPresent(axApp, convId: convId)
    // 首次点击可能已经发出，超时后不再重试，避免重复派发。
    let submitted = verifySubmitted(timeout: kSubmitVerifyTimeoutSec)

    if !submitted {
        if pressErr != .success { return (false, unconfirmedSendPress) }
        return (false, "后台点击发送按钮后输入框未清空，任务可能已发出（MAYBE_SENT），为避免重复发送不再重试")
    }

    if !backupSkipped {
        _ = dismissBackupLimitCardIfPresent(axApp, waitTimeoutSec: kBackupPromptPostDispatchWaitSec, convId: convId)
    }
    return (true, nil)
}

// MARK: - Dump AX Tree

@discardableResult
func dumpAXTree(_ el: AXUIElement, lines: inout [String], maxDepth: Int = 18) -> Bool {
    return walkAX(el, maxDepth: maxDepth) { el, depth in
        let indent = String(repeating: "  ", count: depth)
        let role = axString(el, kAXRoleAttribute)
        let sub = axString(el, kAXSubroleAttribute)
        let id = axString(el, kAXIdentifierAttribute)
        let title = axString(el, kAXTitleAttribute)
        let desc = axString(el, kAXDescriptionAttribute)
        let help = axString(el, kAXHelpAttribute)
        let val = axAttr(el, kAXValueAttribute).map { "\($0)".replacingOccurrences(of: "\n", with: "\\n") } ?? ""
        var parts = [role]
        if !sub.isEmpty { parts.append("sub=\(sub)") }
        if !id.isEmpty { parts.append("id=\(id)") }
        if !title.isEmpty { parts.append("title=\(title.prefix(60))") }
        if !desc.isEmpty { parts.append("desc=\(desc.prefix(60))") }
        if !help.isEmpty { parts.append("help=\(help.prefix(40))") }
        if !val.isEmpty && !val.hasPrefix("<AX") { parts.append("val=\(val.prefix(60))") }
        let acts = axActions(el).filter { !$0.contains("\n") }
        if !acts.isEmpty { parts.append("acts=\(acts.joined(separator: ","))") }
        lines.append("\(indent)- \(parts.joined(separator: " | "))")
        return .descend
    }
}

func dumpWindowAX(_ window: AXUIElement, maxDepth: Int = 18) -> JSONResult {
    var lines: [String] = []
    let truncated = dumpAXTree(window, lines: &lines, maxDepth: maxDepth)
    if axApiDisabled {
        return axScanFailure(JSONResult(ok: false, code: 10, dump: lines))
    }
    if truncated {
        return failure(JSONResult(ok: false, code: 14, dump: lines), 14, "AX 树读取不完整或已截断")
    }
    return JSONResult(ok: true, code: 0, dump: lines)
}
