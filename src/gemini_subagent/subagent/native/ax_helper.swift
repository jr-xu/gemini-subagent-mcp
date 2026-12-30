import Cocoa
import ApplicationServices
import Darwin
import Foundation

// MARK: - Command arguments

func invalidArgument(_ message: String) -> Never {
    emitAndExit(JSONResult(ok: false, code: 2, error: message))
}

func readPromptFile(_ path: String) -> String? {
    let limit = 2 * 1024 * 1024
    let fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    guard fd >= 0 else { return nil }
    defer { close(fd) }
    var info = stat()
    guard fstat(fd, &info) == 0,
          (info.st_mode & S_IFMT) == S_IFREG,
          info.st_nlink == 1,
          info.st_uid == geteuid(),
          info.st_size <= limit else {
        return nil
    }
    var data = Data()
    var chunk = [UInt8](repeating: 0, count: 32 * 1024)
    while true {
        // Read one byte beyond the limit to detect a file that grew after fstat.
        let count = min(chunk.count, limit - data.count + 1)
        let n = read(fd, &chunk, count)
        if n < 0 && errno == EINTR { continue }
        guard n >= 0, data.count + n <= limit else { return nil }
        if n == 0 { return String(data: data, encoding: .utf8) }
        data.append(contentsOf: chunk.prefix(n))
    }
}

struct Options {
    let command: String
    var dir = ""
    var convId = ""
    var prompt = ""
    var model = ""
    var approvals: Set<String> = []
    var skipPostWait = false
    var inspectAttention = false
    var denyHostPrefixed = false
    var requireHostPrefixed = false

    init(_ args: [String]) {
        guard let cmd = args.first else { invalidArgument("缺少子命令") }
        command = cmd
        let required: Set<String>
        var optional: Set<String> = []
        switch cmd {
        case "resolve-mount": required = ["--dir"]
        case "conv-status":
            required = ["--conv-id"]
            optional = ["--approve-tool", "--inspect-attention", "--deny-host-prefixed", "--require-host-prefixed"]
        case "stop-conv": required = ["--conv-id"]
        case "dispatch", "continue-conv":
            optional = ["--model", "--skip-post-wait"]
            if cmd == "dispatch" {
                required = ["--dir", "--prompt-file"]
                optional.insert("--fresh-conversation")
            } else {
                required = ["--conv-id", "--dir", "--prompt-file"]
            }
        case "check", "dump": required = []
        #if AX_HELPER_SELF_TEST
        case "self-test-tool-confirmation": required = []
        #endif
        default: invalidArgument("未知子命令 \(cmd)")
        }

        var values: [String: String] = [:]
        var rest = args.dropFirst()
        while let flag = rest.popFirst() {
            guard required.contains(flag) || optional.contains(flag) else { invalidArgument("无效参数 \(flag)") }
            if flag == "--skip-post-wait" {
                skipPostWait = true
                continue
            }
            if flag == "--inspect-attention" {
                inspectAttention = true
                continue
            }
            if flag == "--deny-host-prefixed" {
                denyHostPrefixed = true
                continue
            }
            if flag == "--require-host-prefixed" {
                requireHostPrefixed = true
                continue
            }
            if flag == "--fresh-conversation" { continue } // Dispatch always starts a new chat.
            guard let value = rest.popFirst(), !value.hasPrefix("--"),
                  !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                invalidArgument("\(flag) 缺少值")
            }
            switch flag {
            case "--approve-tool":
                guard isExactToolName(value) else { invalidArgument("--approve-tool 只接受精确的规范工具名") }
                approvals.insert(value)
            default:
                guard values[flag] == nil else { invalidArgument("重复参数 \(flag)") }
                values[flag] = value
            }
        }
        for flag in required where values[flag] == nil { invalidArgument("\(cmd) 需要 \(flag)") }
        convId = values["--conv-id"] ?? ""
        model = values["--model"] ?? ""
        if let path = values["--dir"] {
            guard path.hasPrefix("/") else { invalidArgument("--dir 需要绝对路径") }
            dir = canonicalPath(path)
        }
        if let file = values["--prompt-file"] {
            guard let text = readPromptFile(file),
                  !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                invalidArgument("--prompt-file 需要非空、可读且不超过 2 MiB 的 UTF-8 普通文件")
            }
            prompt = text
        }
    }
}

func resolveMount(_ target: String) -> JSONResult {
    let account = resolveActiveAccount()
    let alias = account.aliasValue
    let roots = readAuthorizedConnectedFolders(account: account)
    let mount = findBestConnectedRoot(targetCanonical: target, roots: roots)
    let mode = mount == nil ? "unconnected" : (mount == target ? "exact" : "parent")
    return JSONResult(ok: true, code: 0, folder_mode: mode, mount_dir: mount ?? "",
                      target_dir: target, connected_folders: roots, active_user_alias: alias)
}

func failure(_ result: JSONResult, _ code: Int, _ error: String) -> JSONResult {
    var out = result
    out.ok = false
    out.code = code
    out.error = error
    return out
}

// MARK: - Conversation operations

func axScanFailure(_ result: JSONResult, apiDisabled: Bool = axApiDisabled) -> JSONResult {
    return apiDisabled ? failure(result, 10, "Gemini 辅助功能接口不可用")
                       : failure(result, 14, "未能完整读取 Gemini 会话界面")
}

func axOperationFailure(_ result: JSONResult, _ code: Int, _ error: String) -> JSONResult {
    return axApiDisabled ? axScanFailure(result) : failure(result, code, error)
}

func submissionFailure(_ result: JSONResult, _ error: String?) -> JSONResult {
    if let error, error.contains("MAYBE_SENT") { return failure(result, 14, error) }
    return axOperationFailure(result, 14, error ?? "发送任务失败")
}

// Restoring the scroll position cannot undo a submission with a confirmed ID.
func finalizedDispatch(_ result: JSONResult, apiDisabled: Bool) -> JSONResult {
    if apiDisabled && !result.ok && result.error?.contains("MAYBE_SENT") != true {
        return axScanFailure(result, apiDisabled: true)
    }
    if result.ok && apiDisabled && (result.conv_id ?? "").isEmpty {
        return failure(result, 10, "提交后 Gemini 辅助功能接口不可用（MAYBE_SENT）")
    }
    return result
}

// An Allow click is irreversible. Subsequent AX reads are only observations.
func finalizedStatus(_ snapshot: JSONResult, apiDisabled: Bool) -> JSONResult {
    if snapshot.ambiguous == true { return snapshot }
    if let name = snapshot.tool_allowed, !name.isEmpty {
        if snapshot.ok && snapshot.code == 0 { return snapshot }
        // A failed scan cannot establish the default "not found" or idle flags.
        return JSONResult(ok: true, code: 0, error: snapshot.error, gemini_running: snapshot.gemini_running,
                          conv_id: snapshot.conv_id, tool_allowed: name)
    }
    return apiDisabled ? failure(snapshot, 10, "Gemini 辅助功能接口不可用") : snapshot
}

func failedToolPressStatus(_ status: JSONResult, tool: String, error: AXError,
                           original: PendingCard, fresh: JSONResult, afterCards: [PendingCard]) -> JSONResult {
    let observed = fresh.ok && fresh.conv_found == true ? fresh : status
    let detail = "点击确认按钮失败（tool=\(tool), AXPress:\(error.rawValue)）"
    guard mayHavePressedAllow(error) else { return axOperationFailure(observed, 14, detail) }
    if fresh.ok, fresh.is_selected == true, toolCardDismissed(original, after: afterCards) {
        var confirmed = fresh
        confirmed.tool_allowed = tool
        return finalizedStatus(confirmed, apiDisabled: axApiDisabled)
    }
    var unresolved = failure(observed, axApiDisabled ? 10 : 14, "MAYBE_ALLOWED: \(detail)")
    unresolved.ambiguous = true
    return unresolved
}

func conversationStatus(_ axApp: AXUIElement, item: SidebarConvItem, tools: Set<String>,
                        inspectAttention: Bool = false, denyHostPrefixed: Bool = false,
                        requireHostPrefixed: Bool = false) -> JSONResult {
    // Passive query (no --inspect-attention and no --approve-tool) must not steal selection or click a card.
    if !tools.isEmpty || (inspectAttention && isSidebarItemNeedsAttention(item.desc)) {
        guard selectConversation(axApp, item: item, readOnly: tools.isEmpty) != nil else {
            let result = JSONResult(ok: false, code: 14, error: "未确认已切到目标会话", conv_id: item.id)
            return axApiDisabled ? axScanFailure(result) : result
        }
    }
    func snapshot() -> (JSONResult, [PendingCard]) {
        var out = JSONResult(ok: true, code: 0, gemini_running: true, conv_id: item.id,
                             conv_found: false, in_progress: false, needs_attention: false,
                             sidebar_needs_attention: false, has_stop_button: false)
        guard let (window, rows) = readSidebarWithRetry(axApp, read: {
            listSidebarConversations($0, matching: item.id)
        }) else { return (axScanFailure(out), []) }
        guard let current = rows.first else {
            // The previously located conversation may have scrolled out of view.
            let failures = axReadFailures
            guard findSidebarVerticalScrollBar(window) == nil, !axApiDisabled, failures == axReadFailures else {
                return (axScanFailure(out), [])
            }
            return (out, [])
        }
        guard let selected = current.selected else { return (axScanFailure(out), []) }
        guard let cards = selected ? pendingCards(in: window) : [],
              let hasStop = selected ? hasStopButton(window) : false,
              !axApiDisabled else { return (axScanFailure(out), []) }
        let busy = isSidebarItemBusy(current.desc)
        let sidebarNeedsAttention = isSidebarItemNeedsAttention(current.desc)
        out.conv_found = true
        out.is_selected = selected
        out.sidebar_busy = busy
        out.sidebar_desc = current.desc
        out.sidebar_needs_attention = sidebarNeedsAttention
        out.has_stop_button = hasStop
        out.in_progress = busy || hasStop
        out.needs_attention = sidebarNeedsAttention || !cards.isEmpty
        if cards.count == 1, let card = cards.first {
            out.pending_tool_confirmation = card.name
            out.pending_tool_card_excerpt = card.excerpt
        }
        return (out, cards)
    }

    let (status, cards) = snapshot()
    guard status.ok, !tools.isEmpty else {
        return axApiDisabled ? axScanFailure(status) : status
    }
    switch allowToolConfirmation(axApp, convId: item.id, cards: cards, tools: tools,
                                 denyHostPrefixed: denyHostPrefixed,
                                 requireHostPrefixed: requireHostPrefixed) {
    case .rejected:
        return axApiDisabled ? axScanFailure(status) : status
    case .allowed(let name):
        var fresh = snapshot().0
        fresh.tool_allowed = name
        return finalizedStatus(fresh, apiDisabled: axApiDisabled)
    case .pressFailed(let toolName, let err):
        guard let original = cards.first else { return axScanFailure(status) }
        let (fresh, afterCards) = snapshot()
        return failedToolPressStatus(status, tool: toolName, error: err, original: original,
                                     fresh: fresh, afterCards: afterCards)
    }
}

func shouldPressStop(attempts: Int, elapsedSincePress: TimeInterval) -> Bool {
    return attempts < 3 && elapsedSincePress >= 0.6
}

func stopConversation(_ axApp: AXUIElement, item: SidebarConvItem) -> JSONResult {
    var result = JSONResult(ok: true, code: 0, conv_id: item.id, conv_found: true, stopped: false)
    guard selectConversation(axApp, item: item) != nil else {
        return axOperationFailure(result, 14, "未确认已切到目标会话")
    }
    var attempts = 0
    var lastPress = -TimeInterval.infinity
    var idleSamples = 0
    let stopped = waitUntil(timeoutSec: 10, intervalMs: 200) {
        guard let w = selectedWindow(axApp, convId: item.id),
              let current = findSidebarConversationById(w, convId: item.id) else {
            idleSamples = 0
            return false
        }
        let scan = findStopButton(w)
        guard !scan.truncated else {
            idleSamples = 0
            return false
        }
        let busy = isSidebarItemBusy(current.desc)
        result.sidebar_desc = current.desc
        result.sidebar_busy = busy
        result.has_stop_button = scan.match != nil
        result.in_progress = busy || scan.match != nil
        if let button = scan.match {
            idleSamples = 0
            let now = ProcessInfo.processInfo.systemUptime
            if shouldPressStop(attempts: attempts, elapsedSincePress: now - lastPress),
               selectedWindow(axApp, convId: item.id) != nil {
                attempts += 1
                lastPress = now
                axPress(button)
            }
            return false
        }
        // A single empty frame can precede a delayed stop button.
        idleSamples = busy ? 0 : idleSamples + 1
        return idleSamples >= 2
    }
    result.stopped = stopped
    return stopped ? result : axOperationFailure(result, 14, "等待会话停止超时")
}

func sendPrompt(_ axApp: AXUIElement, options: Options, result: JSONResult) -> JSONResult {
    var out = result
    guard let id = out.conv_id, let initial = selectedWindow(axApp, convId: id),
          hasStopButton(initial) == false, readyComposer(initial) != nil else {
        return axOperationFailure(out, 14, "目标会话未就绪或输入框已有草稿，取消切换模型和发送")
    }
    let model = selectModelIfNeeded(axApp, targetModel: options.model)
    out.model_changed = model.changed
    guard model.ok else {
        out.available_models = model.availableModels
        return axOperationFailure(out, 14, model.error ?? "切换模型失败")
    }
    guard let w = selectedWindow(axApp, convId: id), hasStopButton(w) == false,
          let composer = readyComposer(w) else { return axOperationFailure(out, 14, "目标会话或输入框状态已变化，取消发送") }
    let sent = inputAndSendPromptBackground(axApp, composer: composer, prompt: options.prompt, convId: id,
                                            skipPostWait: options.skipPostWait)
    if !sent.ok { return submissionFailure(out, sent.error) }
    out.continued = true
    return out
}

func continueConversation(_ axApp: AXUIElement, item: SidebarConvItem, options: Options, mount: String) -> JSONResult {
    var result = JSONResult(ok: true, code: 0, mount_dir: mount, conv_id: item.id, conv_found: true,
                            in_progress: isSidebarItemBusy(item.desc), needs_attention: isSidebarItemNeedsAttention(item.desc),
                            sidebar_busy: isSidebarItemBusy(item.desc), sidebar_desc: item.desc, continued: false)
    if isSidebarItemBusyOrNeedsAttention(item.desc) { return result }
    let outcome = selectConversationDetailed(axApp, item: item)
    guard let w = outcome.window else {
        let reason = outcome.reason ?? "unknown"
        result.switch_diag = ["\(item.id):\(reason)"]
        return axOperationFailure(result, 14, "未确认已切到目标会话（\(reason)）")
    }
    guard let hasStop = hasStopButton(w) else { return axScanFailure(result) }
    if hasStop {
        result.has_stop_button = true
        result.in_progress = true
        return result
    }
    guard let cards = pendingCards(in: w) else { return axScanFailure(result) }
    if !cards.isEmpty {
        result.needs_attention = true
        return result
    }
    // Rely on the persistent folder chip for explicitly addressed continue-conv so long
    // conversations whose opening prompt scrolled out of SwiftUI's viewport do not fail.
    guard let matches = hasExactFolderChip(w, mount: mount) else { return axScanFailure(result) }
    guard matches else {
        return axOperationFailure(result, 13, "会话目录标签不匹配，拒绝续跑")
    }
    let backup = findBackupLimitContinueButton(w)
    guard !backup.truncated else { return axScanFailure(result) }
    if backup.match != nil {
        result.in_progress = dismissBackupLimitCardIfPresent(axApp, convId: item.id)
        return axApiDisabled ? axScanFailure(result) : result
    }
    return sendPrompt(axApp, options: options, result: result)
}

func newSelectedConversation(before: Set<String>, selected: Set<String>) -> String? {
    guard selected.count == 1, let id = selected.first, !before.contains(id) else { return nil }
    return id
}

func classifyCheckUIWarning(
    mainWindowReady: Bool,
    sidebarReady: Bool,
    hasBlockingSheet: Bool,
    detail: String? = nil
) -> String? {
    if !mainWindowReady { return "no_main_window" }
    if hasBlockingSheet { return "window_sheet_present" }
    if !sidebarReady {
        if let detail, !detail.isEmpty { return "sidebar_unreadable(\(detail))" }
        return "sidebar_unreadable"
    }
    return nil
}

func buildCheckLandmarks(
    sidebarFound: Bool,
    sidebarRowCount: Int,
    newChatFound: Bool,
    inputFieldFound: Bool,
    sendButtonFound: Bool,
    stopButtonFound: Bool,
    modePickerFound: Bool,
    modelPickerFound: Bool,
    folderChipFound: Bool,
    confirmationCardCount: Int
) -> [String: LandmarkStatus] {
    return [
        "sidebar_list": LandmarkStatus(found: sidebarFound, count: max(0, sidebarRowCount)),
        "new_chat_button": LandmarkStatus(found: newChatFound, count: newChatFound ? 1 : 0),
        "input_field": LandmarkStatus(found: inputFieldFound, count: inputFieldFound ? 1 : 0),
        "send_button": LandmarkStatus(found: sendButtonFound, count: sendButtonFound ? 1 : 0),
        "stop_button": LandmarkStatus(found: stopButtonFound, count: stopButtonFound ? 1 : 0),
        "mode_picker": LandmarkStatus(found: modePickerFound, count: modePickerFound ? 1 : 0),
        "model_picker": LandmarkStatus(found: modelPickerFound, count: modelPickerFound ? 1 : 0),
        "folder_chip": LandmarkStatus(found: folderChipFound, count: folderChipFound ? 1 : 0),
        "confirmation_card": LandmarkStatus(found: confirmationCardCount > 0, count: max(0, confirmationCardCount)),
    ]
}

private func collectCheckLandmarks(
    _ mw: AXUIElement,
    sidebar: (rows: [SidebarConvItem], selected: Set<String>)?
) -> [String: LandmarkStatus] {
    let cards = pendingCards(in: mw) ?? []
    return buildCheckLandmarks(
        sidebarFound: sidebar != nil,
        sidebarRowCount: sidebar?.rows.count ?? 0,
        newChatFound: findNewChatButton(mw) != nil,
        inputFieldFound: findComposerTextArea(mw) != nil,
        sendButtonFound: findSendButton(mw) != nil,
        stopButtonFound: findStopButton(mw).match != nil,
        modePickerFound: findTaskModeButton(mw) != nil,
        modelPickerFound: findModelSelectorButton(mw) != nil,
        folderChipFound: findRemoveFolderButton(mw).match != nil || findFolderButton(mw) != nil,
        confirmationCardCount: cards.count
    )
}

private func attemptSafeDispatchUIHeal(_ axApp: AXUIElement) {
    guard !axApiDisabled else { return }
    let mw = getMainWindow(axApp) ?? ensureMainWindow(axApp)
    guard let mw else { return }
    // Only dismiss benign open menus and raise the main window; never click sheets or confirmation dialogs.
    if let openMenu = searchOutsideOutline(mw, maxDepth: 8, matches: { _, role in role == "AXMenu" }).match {
        axCancel(openMenu)
    }
    _ = axPerformAction(mw, kAXRaiseAction)
    usleep(200_000)
}

private func runMountedFreshConversation(_ axApp: AXUIElement, options: Options, mount: String,
                                         roots: [String]? = nil) -> JSONResult {
    let authorizedRoots = roots ?? readAuthorizedConnectedFolders()
    var result = JSONResult(ok: true, code: 0, folder_mode: mount == options.dir ? "exact" : "parent",
                            mount_dir: mount, target_dir: options.dir)
    func sidebarFailure(_ stage: String, _ message: String = "无法读取侧边栏会话列表") -> JSONResult {
        result.switch_diag = ["sidebar:\(axApiDisabled ? "api_disabled" : stage)"]
        return axOperationFailure(result, 13, "\(message)（\(stage)）")
    }
    var sidebarVis = ensureSidebarVisibleDetailed(axApp)
    if !sidebarVis.ok && !axApiDisabled {
        attemptSafeDispatchUIHeal(axApp)
        sidebarVis = ensureSidebarVisibleDetailed(axApp)
    }
    guard sidebarVis.ok else {
        return sidebarFailure(sidebarVis.reason ?? "unavailable")
    }
    var initialRead = readSidebarWithRetry(axApp, maxAttempts: 2, read: readVisibleSidebarState)
    if initialRead == nil && !axApiDisabled {
        attemptSafeDispatchUIHeal(axApp)
        initialRead = readSidebarWithRetry(axApp, maxAttempts: 1, read: readVisibleSidebarState)
    }
    guard let initial = initialRead?.window, var initialState = initialRead?.state else {
        return sidebarFailure("initial_read:\(lastAxReadFailureDetail ?? "unreadable")")
    }
    let scrollFailures = axReadFailures
    let (scrollBefore, hasScrollBar): (Double?, Bool) = withAXFailureTracking {
        let pos = readSidebarScrollPos(initial)
        let hasBar = pos != nil || findSidebarVerticalScrollBar(initial) != nil
        return (pos, hasBar)
    }
    guard !axApiDisabled, scrollFailures == axReadFailures else {
        return sidebarFailure("scroll_probe:\(lastAxReadFailureDetail ?? "ax_err")")
    }
    if scrollBefore == nil && hasScrollBar {
        return sidebarFailure("scroll_pos_unreadable")
    }
    var didScroll = false
    defer {
        restoreSidebarScrollPosition(axApp, scrollBefore: scrollBefore, didScroll: didScroll)
    }
    func scrollToTop(_ w: AXUIElement, from position: Double?) -> Bool {
        guard let position else { return findSidebarVerticalScrollBar(w) == nil }
        if position == 0 { return true }
        guard setSidebarScrollPos(w, value: 0) else { return false }
        didScroll = true
        usleep(kSidebarScrollSettleUs)
        return waitUntil(timeoutSec: kSidebarToggleTimeoutSec) {
            guard let current = getMainWindow(axApp) else { return false }
            return readSidebarScrollPos(current) == 0
        }
    }

    let before: Set<String>
    let priorSelection: Set<String>
    if let startPos = scrollBefore {
        if initialState.rows.isEmpty {
            if startPos > 0 {
                guard scrollToTop(initial, from: startPos),
                      let (_, topState) = readSidebarWithRetry(axApp, read: readVisibleSidebarState) else {
                    return sidebarFailure("scroll_top_empty:\(lastAxReadFailureDetail ?? "unreadable")",
                                          "无法定位侧边栏顶部或读取会话列表")
                }
                initialState = topState
            }
        }
        if initialState.rows.isEmpty {
            before = []
            priorSelection = []
        } else {
            var allIDs = Set(initialState.rows.map(\.id))
            var allSelected = initialState.selected
            var scanError: String? = nil
            let effectiveStartPos = didScroll ? 0.0 : startPos
            let complete = scanSidebarPositions { target in
                if target == 0 && effectiveStartPos == 0 {
                    return Set(initialState.rows.map(\.id))
                }
                guard let w = getMainWindow(axApp), setSidebarScrollPos(w, value: target) else {
                    scanError = "scroll_set:\(target)"
                    return nil
                }
                didScroll = true
                usleep(kSidebarScrollSettleUs)
                guard let (_, state) = readSidebarWithRetry(axApp, read: readVisibleSidebarState),
                      !state.rows.isEmpty else {
                    scanError = "scan_read:\(lastAxReadFailureDetail ?? "incomplete")"
                    return nil
                }
                let ids = Set(state.rows.map(\.id))
                allIDs.formUnion(ids)
                allSelected.formUnion(state.selected)
                return ids
            }
            guard complete, !axApiDisabled else {
                let reason = scanError ?? (axApiDisabled ? "api_disabled" : "full_scan_incomplete")
                return sidebarFailure(reason, "无法完整枚举侧边栏会话列表")
            }
            guard let afterScanWin = getMainWindow(axApp),
                  scrollToTop(afterScanWin, from: readSidebarScrollPos(afterScanWin)),
                  let (_, topState) = readSidebarWithRetry(axApp, read: readVisibleSidebarState) else {
                return sidebarFailure("scroll_top_after_scan:\(lastAxReadFailureDetail ?? "unreadable")",
                                      "无法定位侧边栏顶部或读取会话列表")
            }
            allIDs.formUnion(topState.rows.map(\.id))
            allSelected.formUnion(topState.selected)
            before = allIDs
            priorSelection = allSelected
        }
    } else {
        before = Set(initialState.rows.map(\.id))
        priorSelection = initialState.selected
    }

    let started = startNewTask(axApp, priorIDs: before, priorSelection: priorSelection)
    guard started.ok else {
        let reason = started.reason ?? "unknown"
        result.switch_diag = ["start_new_task:\(reason)"]
        return axOperationFailure(result, 12, "未能确认新对话已切换到任务模式（\(reason)）")
    }
    if let error = mountConnectedFolder(axApp, mount: mount, roots: authorizedRoots) { return axOperationFailure(result, 13, error) }
    if !options.model.isEmpty {
        let model = selectModelIfNeeded(axApp, targetModel: options.model)
        result.model_changed = model.changed
        guard model.ok else {
            result.available_models = model.availableModels
            return axOperationFailure(result, 14, model.error ?? "模型切换失败")
        }
    }

    // Menu actions can replace the entire pane. Allow a brief UI settle, then write only to the verified composer.
    var verifiedComposer: AXUIElement? = nil
    var preSendReason = "unknown"
    _ = waitUntil(timeoutSec: 1.5, intervalMs: 60) {
        withAXFailureTracking {
            let reads = axReadFailures
            guard let w = getMainWindow(axApp) else { preSendReason = "no_window"; return false }
            guard hasExactFolderChip(w, mount: mount, roots: authorizedRoots) == true else { preSendReason = "folder_chip"; return false }
            guard let sidebarState = readVisibleSidebarState(w) else {
                preSendReason = "sidebar_state(\(lastAxReadFailureDetail ?? "unreadable"))"; return false
            }
            guard freshPaneIsIdle(priorIDs: before, selected: sidebarState.selected, hasStop: hasStopButton(w)) else {
                preSendReason = "not_idle"; return false
            }
            guard let area = readyComposer(w) else { preSendReason = "composer"; return false }
            guard reads == axReadFailures else {
                preSendReason = "ax_reads(\(lastAxReadFailureDetail ?? "err"))"; return false
            }
            guard !axApiDisabled else { preSendReason = "api_disabled"; return false }
            verifiedComposer = area
            return true
        }
    }
    guard let composer = verifiedComposer else {
        return axOperationFailure(result, 14, "新对话、挂载目录或输入框状态已变化，取消发送（\(preSendReason)）")
    }
    let sent = inputAndSendPromptBackground(axApp, composer: composer, prompt: options.prompt,
                                            skipPostWait: options.skipPostWait) { w in
        guard hasExactFolderChip(w, mount: mount, roots: authorizedRoots) == true else { return false }
        return readVisibleSidebarState(w).map {
            freshPaneIsIdle(priorIDs: before, selected: $0.selected, hasStop: false)
        } == true
    }
    guard sent.ok else { return submissionFailure(result, sent.error) }

    func newSelectedItem(_ rows: [SidebarConvItem]) -> SidebarConvItem? {
        guard let selected = selectedConversationIDs(rows),
              let id = newSelectedConversation(before: before, selected: selected) else { return nil }
        return rows.first { $0.id == id }
    }
    if ensureSidebarVisible(axApp), let current = getMainWindow(axApp) {
        _ = scrollToTop(current, from: readSidebarScrollPos(current))
        _ = waitUntil(timeoutSec: 8, intervalMs: 120) {
            guard let w = getMainWindow(axApp), let rows = listSidebarConversations(w) else { return false }
            result.conv_id = newSelectedItem(rows)?.id
            return result.conv_id != nil
        }
        if result.conv_id == nil {
            // Pinned rows can push the new conversation out of the top viewport.
            let search = findSidebarConversationWithScroll(axApp, find: newSelectedItem)
            didScroll = didScroll || search.scrolled
            result.conv_id = search.item?.id
        }
    }
    guard result.conv_id != nil else {
        return failure(result, 14, "提交后未确认新会话 ID（MAYBE_SENT）")
    }
    return result
}

func runConversationCommand(_ axApp: AXUIElement, window: AXUIElement, options: Options, mount: String) -> JSONResult {
    let id = options.convId
    let status = options.command == "conv-status"
    var missing = JSONResult(ok: true, code: 0, gemini_running: true, conv_id: id,
                             conv_found: false, in_progress: false, needs_attention: false,
                             sidebar_needs_attention: false)
    if !status { missing = failure(missing, 13, "侧边栏未找到会话 \(id)") }
    guard id.hasPrefix("sidebar.conversation.") else { return missing }
    if status, let visibleItem = findSidebarConversationById(window, convId: id) {
        let result = conversationStatus(axApp, item: visibleItem, tools: options.approvals,
                                        inspectAttention: options.inspectAttention,
                                        denyHostPrefixed: options.denyHostPrefixed,
                                        requireHostPrefixed: options.requireHostPrefixed)
        return finalizedStatus(result, apiDisabled: axApiDisabled)
    }
    guard ensureSidebarVisible(axApp) else { return axScanFailure(missing) }
    let search = findSidebarConversationWithScroll(axApp) { rows in rows.first { $0.id == id } }
    var result = search.complete ? missing : axScanFailure(missing)
    if let item = search.item {
        switch options.command {
        case "conv-status":
            result = conversationStatus(axApp, item: item, tools: options.approvals,
                                        inspectAttention: options.inspectAttention,
                                        denyHostPrefixed: options.denyHostPrefixed,
                                        requireHostPrefixed: options.requireHostPrefixed)
        case "continue-conv": result = continueConversation(axApp, item: item, options: options, mount: mount)
        case "stop-conv": result = stopConversation(axApp, item: item)
        default: invalidArgument("未知会话操作")
        }
    }
    restoreSidebarScrollPosition(axApp, scrollBefore: search.scrollBefore, didScroll: search.scrolled)
    return status ? finalizedStatus(result, apiDisabled: axApiDisabled) : result
}

// MARK: - Entry point

func runAXCommand(_ options: Options) -> JSONResult {
    let cmd = options.command
    var diagnostic = screenDiagnostic()
    let trusted = AXIsProcessTrusted()
    diagnostic.trusted = trusted
    if cmd == "check" {
        let account = resolveActiveAccount()
        let runningApp = getGeminiApp()
        diagnostic.gemini_running = runningApp != nil
        diagnostic.gemini_installed = FileManager.default.fileExists(atPath: kGeminiAppPath)
        diagnostic.active_user_alias = account.aliasValue
        diagnostic.connected_folders = readAuthorizedConnectedFolders(account: account)
        guard trusted else { return failure(diagnostic, 10, "缺少 macOS 辅助功能权限") }
        guard diagnostic.gemini_installed == true else { return failure(diagnostic, 11, "未找到 Gemini.app") }
        if diagnostic.ok, let app = runningApp {
            let axApp = AXUIElementCreateApplication(app.processIdentifier)
            let sidebar = readSidebarWithRetry(axApp, read: readVisibleSidebarState)
            let mw = sidebar?.window ?? getMainWindow(axApp)
            let windowReady = mw != nil
            let hasSheet = mw.map { !windowSheetChildren($0).isEmpty } ?? false
            let sidebarReady = sidebar != nil
            let landmarks = !axApiDisabled ? mw.map { collectCheckLandmarks($0, sidebar: sidebar?.state) } : nil
            if axApiDisabled {
                return failure(diagnostic, 10, "Gemini 辅助功能接口不可用")
            }
            diagnostic.main_window_ready = windowReady
            diagnostic.sidebar_ready = sidebarReady
            diagnostic.ui_warning = classifyCheckUIWarning(
                mainWindowReady: windowReady,
                sidebarReady: sidebarReady,
                hasBlockingSheet: hasSheet,
                detail: lastAxReadFailureDetail
            )
            diagnostic.landmarks = landmarks
        }
        return diagnostic
    }

    guard diagnostic.ok else { return diagnostic }
    guard trusted else { return failure(diagnostic, 10, "缺少 macOS 辅助功能权限") }

    var mount = ""
    var connectedRoots: [String] = []
    if !options.dir.isEmpty {
        var directory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: options.dir, isDirectory: &directory), directory.boolValue
        else { return failure(diagnostic, 2, "目标目录不存在") }
        let resolved = resolveMount(options.dir)
        guard let root = resolved.mount_dir, !root.isEmpty else {
            return failure(resolved, 13, "目标目录不在已连接的文件夹内")
        }
        let roots = resolved.connected_folders ?? []
        guard hasUniqueFolderBasename(mount: root, roots: roots) else {
            return failure(resolved, 13, "多个已连接目录同名，无法通过目录标签确认挂载路径")
        }
        mount = root
        connectedRoots = roots
    }

    preventDisplaySleep()
    let mayLaunch = cmd == "dispatch"
    let app = mayLaunch ? ensureGeminiRunning() : getGeminiApp()
    if app == nil && cmd == "conv-status" {
        return JSONResult(ok: true, code: 0, gemini_running: false, conv_id: options.convId,
                          conv_found: false, in_progress: false, needs_attention: false,
                          sidebar_needs_attention: false)
    }
    guard let app = app else { return failure(diagnostic, 11, "Gemini.app 未运行或启动失败") }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    guard let window = mayLaunch ? ensureMainWindow(axApp) : getMainWindow(axApp) else {
        if axApiDisabled { return axScanFailure(diagnostic) }
        var missing = screenDiagnostic()
        if !missing.ok { return missing }
        missing.window_unavailable_reason = "no_main_window"
        return failure(missing, 11, "未找到 Gemini 主窗口")
    }
    switch cmd {
    case "dump":
        return dumpWindowAX(window)
    case "dispatch":
        let result = runMountedFreshConversation(axApp, options: options, mount: mount, roots: connectedRoots)
        return finalizedDispatch(result, apiDisabled: axApiDisabled)
    default:
        return runConversationCommand(axApp, window: window, options: options, mount: mount)
    }
}

@main
enum AXHelperCLI {
    static func main() {
        let options = Options(Array(CommandLine.arguments.dropFirst()))
        switch options.command {
        #if AX_HELPER_SELF_TEST
        case "self-test-tool-confirmation":
            emitAndExit(selfTestToolConfirmation())
        #endif
        case "resolve-mount":
            emitAndExit(resolveMount(options.dir))
        default:
            AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), 2.0)
            var result = runAXCommand(options)
            if options.command == "dispatch" { result.dispatch_mode = "fresh" }
            emitAndExit(result)
        }
    }
}
