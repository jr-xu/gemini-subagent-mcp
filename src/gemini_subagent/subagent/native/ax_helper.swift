import Cocoa
import ApplicationServices
import Darwin
import Foundation
import IOKit.pwr_mgt

// MARK: - Exit codes
// 0: success
// 10: missing Accessibility permission
// 11: Gemini.app not installed or failed to launch / no main window
// 12: failed to switch to Task mode / start new task
// 13: failed to connect folder (or target outside connected roots)
// 14: failed to input prompt or submit
// 2: invalid CLI arguments

let kGeminiBundleID = "com.google.GeminiMacOS"
let kGeminiAppPath = "/Applications/Gemini.app"
let kDefaultPlistRelPath = "Library/Preferences/com.google.GeminiMacOS.plist"
let kDefaultAccountConfigRelPath = "Library/Application Support/com.google.GeminiMacOS/account_config"
let kConnectedFoldersPlistKeySuffix = "_connected_folders_bookmarks"

let kDefaultMaxAXDepth = 25
let kMaxAXNodes = 20_000
let kDefaultPollIntervalMs: UInt32 = 80
let kMenuPollIntervalMs: UInt32 = 25
let kFolderMenuPressTimeoutSec: Float = 4.0
let kFolderMenuAppearTimeoutSec: Double = 2.5
let kMenuCloseWaitSec = Double(kFolderMenuPressTimeoutSec) + 0.5
let kMainWindowMinHeight: CGFloat = 200
let kAppLaunchTimeoutSec: Double = 15.0
let kWindowAppearTimeoutSec: Double = 5.0
let kModeSwitchTimeoutSec: Double = 4.0
let kSendEnableTimeoutSec: Double = 3.0
let kSubmitVerifyTimeoutSec: Double = 5.0
let kBackupPromptPostDispatchWaitSec: Double = 1.5
let kSkipPostWaitSettleUs: UInt32 = 150_000
let kSkipPostWaitQuickVerifySec: Double = 2.0
let kBackupPromptDismissWaitSec: Double = 2.0
let kSidebarToggleTimeoutSec: Double = 1.5
let kConvSwitchTimeoutSec: Double = 1.5
let kSidebarMaxScrollSteps = 160
let kSidebarScrollSettleUs: UInt32 = 150_000
let kSidebarScrollRestoreUs: UInt32 = 100_000

struct JSONResult: Codable {
    var ok: Bool
    var code: Int
    var message: String?
    var error: String?
    var folder_mode: String?
    var mount_dir: String?
    var target_dir: String?
    var trusted: Bool?
    var gemini_running: Bool?
    var gemini_installed: Bool?
    var connected_folders: [String]?
    var active_user_alias: String?
    var conv_id: String?
    var dispatch_mode: String?
    var switch_diag: [String]?
    var conv_found: Bool?
    var in_progress: Bool?
    var needs_attention: Bool?
    var sidebar_needs_attention: Bool?
    var sidebar_busy: Bool?
    var has_stop_button: Bool?
    var sidebar_desc: String?
    var continued: Bool?
    var stopped: Bool?
    var is_selected: Bool?
    var pending_tool_confirmation: String?
    var pending_tool_card_excerpt: String?
    var dump: [String]?
    var tool_allowed: String?
    var ambiguous: Bool? = nil
    var model_changed: Bool?
    var available_models: [String]?
    var screen_locked: Bool?
    var display_asleep: Bool?
    var password_required: Bool?
    var window_unavailable_reason: String?
    var main_window_ready: Bool?
    var sidebar_ready: Bool?
    var ui_warning: String?
    var landmarks: [String: LandmarkStatus]?
}

struct LandmarkStatus: Codable, Equatable {
    let found: Bool
    let count: Int
}

private var displayAssertion: IOPMAssertionID = 0

func preventDisplaySleep() {
    var assertion: IOPMAssertionID = 0
    let ret = IOPMAssertionCreateWithName(
        kIOPMAssertionTypePreventUserIdleDisplaySleep as CFString,
        IOPMAssertionLevel(kIOPMAssertionLevelOn),
        "Gemini Subagent AX" as CFString, &assertion
    )
    if ret == kIOReturnSuccess {
        displayAssertion = assertion
    }
}

func emitAndExit(_ res: JSONResult) -> Never {
    if displayAssertion != 0 { IOPMAssertionRelease(displayAssertion) }
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.withoutEscapingSlashes]
    if let data = try? encoder.encode(res), let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":\(res.ok),\"code\":\(res.code)}")
    }
    fflush(stdout)
    exit(Int32(res.code))
}

// MARK: - Path & Plist Connected Folder Helpers

func canonicalPath(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s == "~" {
        s = NSHomeDirectory()
    } else if s.hasPrefix("~/") {
        s = NSHomeDirectory() + String(s.dropFirst(1))
    }
    if let resolved = realpath(s, nil) {
        defer { free(resolved) }
        return String(cString: resolved)
    }
    var curURL = URL(fileURLWithPath: s).standardizedFileURL
    var suffix: [String] = []
    while curURL.path != "/" {
        if let resolved = realpath(curURL.path, nil) {
            defer { free(resolved) }
            return suffix.reversed().reduce(String(cString: resolved)) { base, part in
                base == "/" ? "/\(part)" : "\(base)/\(part)"
            }
        }
        let comp = curURL.lastPathComponent
        let parent = curURL.deletingLastPathComponent()
        if parent.path == curURL.path { break }
        if !comp.isEmpty && comp != "/" {
            suffix.append(comp)
        }
        curURL = parent
    }
    let base: String
    if let resolved = realpath(curURL.path, nil) {
        defer { free(resolved) }
        base = String(cString: resolved)
    } else {
        base = curURL.path
    }
    return suffix.reversed().reduce(base) { acc, part in
        acc == "/" ? "/\(part)" : "\(acc)/\(part)"
    }
}

func customPlistEnvPath() -> String? {
    guard let path = ProcessInfo.processInfo.environment["GEMINI_SUBAGENT_PLIST"]?.trimmingCharacters(in: .whitespacesAndNewlines),
          !path.isEmpty else { return nil }
    return path
}

func plistPath() -> String {
    if let custom = customPlistEnvPath() {
        return canonicalPath(custom)
    }
    return NSHomeDirectory() + "/" + kDefaultPlistRelPath
}

private let kBroadMountRoots: Set<String> = [
    "/",
    "/users",
    "/volumes",
    "/tmp",
    "/private/tmp",
    "/system/volumes/data",
    "/system/volumes/data/users",
    "/system/volumes/data/volumes",
    "/system/volumes/data/private/tmp",
]

func isAllowedMountRoot(_ path: String) -> Bool {
    guard path.hasPrefix("/") else { return false }
    var trimmed = path
    while trimmed.count > 1 && trimmed.hasSuffix("/") {
        trimmed.removeLast()
    }
    return !kBroadMountRoots.contains(trimmed.lowercased())
}

private func isExistingDirectory(_ path: String) -> Bool {
    var isDir: ObjCBool = false
    return FileManager.default.fileExists(atPath: path, isDirectory: &isDir) && isDir.boolValue
}

func isUnaliasedExistingDirectory(_ rawPath: String) -> Bool {
    guard rawPath.hasPrefix("/") else { return false }
    var normalized = rawPath
    while normalized.count > 1 && normalized.hasSuffix("/") {
        normalized.removeLast()
    }
    var st = stat()
    guard lstat(normalized, &st) == 0, (st.st_mode & S_IFMT) == S_IFDIR else { return false }
    let parts = normalized.split(separator: "/", omittingEmptySubsequences: true)
    var cur = ""
    for (idx, part) in parts.enumerated() {
        guard part != ".", part != ".." else { return false }
        cur += "/" + part
        var cst = stat()
        guard lstat(cur, &cst) == 0 else { return false }
        let kind = cst.st_mode & S_IFMT
        if kind == S_IFLNK {
            // Allow only macOS root-owned top-level system aliases (e.g. /var -> private/var).
            guard idx == 0, cst.st_uid == 0, (cst.st_mode & 0o022) == 0 else { return false }
            continue
        }
        guard kind == S_IFDIR else { return false }
    }
    return !cur.isEmpty
}

func isPath(_ targetCanonical: String, under rootCanonical: String) -> Bool {
    guard isAllowedMountRoot(rootCanonical) else { return false }
    if targetCanonical == rootCanonical { return true }
    let prefix = rootCanonical.hasSuffix("/") ? rootCanonical : (rootCanonical + "/")
    return targetCanonical.hasPrefix(prefix)
}

func accountConfigPath() -> String? {
    if let custom = ProcessInfo.processInfo.environment["GEMINI_SUBAGENT_ACCOUNT_CONFIG"] {
        let trimmed = custom.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : canonicalPath(trimmed)
    }
    if customPlistEnvPath() != nil {
        // 测试或自定义 plist 未显式指定 GEMINI_SUBAGENT_ACCOUNT_CONFIG 时，不读取宿主机真实 account_config，避免跨环境串扰
        return nil
    }
    return NSHomeDirectory() + "/" + kDefaultAccountConfigRelPath
}

func readProtobufVarint(_ bytes: [UInt8], offset: inout Int) -> UInt64? {
    var result: UInt64 = 0
    var shift: UInt64 = 0
    while offset < bytes.count {
        let byte = bytes[offset]
        offset += 1
        if shift == 63 && byte > 1 {
            return nil
        }
        result |= UInt64(byte & 0x7F) << shift
        if (byte & 0x80) == 0 {
            return result
        }
        shift += 7
        if shift > 63 {
            return nil
        }
    }
    return nil
}

/// 解析 Gemini.app `account_config`（protobuf `argo.auth.AccountManagerConfig`）中的 field 4 (`active_user_alias`)。
func parseActiveUserAliasFromAccountConfigData(_ data: Data) -> String? {
    let bytes = [UInt8](data)
    var offset = 0
    var activeAlias: String? = nil

    while offset < bytes.count {
        guard let tag = readProtobufVarint(bytes, offset: &offset) else { return nil }
        let fieldNumber = tag >> 3
        let wireType = tag & 0x7
        guard fieldNumber > 0 else { return nil }

        switch wireType {
        case 0: // varint
            guard readProtobufVarint(bytes, offset: &offset) != nil else { return nil }
        case 1: // 64-bit
            guard bytes.count - offset >= 8 else { return nil }
            offset += 8
        case 2: // length-delimited
            guard let lenU64 = readProtobufVarint(bytes, offset: &offset),
                  lenU64 <= UInt64(bytes.count - offset) else { return nil }
            let len = Int(lenU64)
            let start = offset
            offset += len
            if fieldNumber == 4 {
                if len == 0 {
                    activeAlias = nil
                } else {
                    guard let raw = String(bytes: bytes[start..<offset], encoding: .utf8) else { return nil }
                    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !trimmed.isEmpty,
                          trimmed == raw,
                          trimmed.unicodeScalars.allSatisfy({ $0.value >= 0x21 && $0.value <= 0x7E }) else {
                        return nil
                    }
                    activeAlias = trimmed
                }
            }
        case 5: // 32-bit
            guard bytes.count - offset >= 4 else { return nil }
            offset += 4
        default:
            return nil
        }
    }
    return activeAlias
}

enum ActiveAccountResolution: Equatable {
    case alias(String)
    case noAccountConfig
    case invalidOrSignedOut

    var aliasValue: String? {
        if case .alias(let value) = self { return value }
        return nil
    }
}

func resolveActiveAccount() -> ActiveAccountResolution {
    if let raw = ProcessInfo.processInfo.environment["GEMINI_SUBAGENT_USER_ALIAS"]?.trimmingCharacters(in: .whitespacesAndNewlines),
       !raw.isEmpty {
        return .alias(raw)
    }
    guard let cfgPath = accountConfigPath() else {
        return .noAccountConfig
    }
    guard FileManager.default.fileExists(atPath: cfgPath) else {
        return .noAccountConfig
    }
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: cfgPath)),
          let alias = parseActiveUserAliasFromAccountConfigData(data) else {
        return .invalidOrSignedOut
    }
    return .alias(alias)
}

func connectedFolderBookmarkDicts(in dict: NSDictionary, account: ActiveAccountResolution) -> [[String: Data]] {
    switch account {
    case .alias(let alias):
        guard !alias.isEmpty else { return [] }
        let key = alias + kConnectedFoldersPlistKeySuffix
        if let bms = dict[key] as? [String: Data] {
            return [bms]
        }
        return []
    case .invalidOrSignedOut:
        // account_config exists on disk but is empty/corrupt/unparseable: fail closed.
        return []
    case .noAccountConfig:
        var out: [[String: Data]] = []
        let keys = (dict.allKeys as? [String] ?? []).sorted()
        for key in keys {
            let isBookmarkKey = (key.count > kConnectedFoldersPlistKeySuffix.count && key.hasSuffix(kConnectedFoldersPlistKeySuffix))
                || key == "connected_folders_bookmarks"
            guard isBookmarkKey, let bms = dict[key] as? [String: Data] else { continue }
            out.append(bms)
        }
        return out
    }
}

func readAuthorizedConnectedFolders(account: ActiveAccountResolution = resolveActiveAccount()) -> [String] {
    let path = plistPath()
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
          let dict = try? PropertyListSerialization.propertyList(from: data, format: nil) as? NSDictionary
    else { return [] }
    var paths: Set<String> = []

    for bms in connectedFolderBookmarkDicts(in: dict, account: account) {
        for (_, data) in bms {
            // 优先通过 resourceValues 读取书签路径，避免在 macOS 27.3 下每次调用
            // URL(resolvingBookmarkData:) 消费 Gemini.app 应用沙盒扩展向 stderr 打印 sandbox_extension_consume failed: 22。
            if let vals = URL.resourceValues(forKeys: [.pathKey], fromBookmarkData: data),
               let rawPath = vals.path, !rawPath.isEmpty {
                guard isUnaliasedExistingDirectory(rawPath) else { continue }
                let p = canonicalPath(rawPath)
                if isAllowedMountRoot(p) && isExistingDirectory(p) {
                    paths.insert(p)
                }
                continue
            }
            var isStale = false
            if let url = try? URL(
                resolvingBookmarkData: data,
                options: [.withoutUI, .withoutMounting],
                relativeTo: nil,
                bookmarkDataIsStale: &isStale
            ), !isStale, isUnaliasedExistingDirectory(url.path) {
                let p = canonicalPath(url.path)
                if isAllowedMountRoot(p) && isExistingDirectory(p) {
                    paths.insert(p)
                }
            }
        }
    }
    if customPlistEnvPath() != nil,
       let testArr = dict["test_connected_folders"] as? [String] {
        for raw in testArr {
            let p = canonicalPath(raw)
            if isAllowedMountRoot(p) {
                paths.insert(p)
            }
        }
    }
    return paths.sorted()
}

func findBestConnectedRoot(targetCanonical: String, roots: [String]) -> String? {
    var best: String? = nil
    for raw in roots {
        let r = canonicalPath(raw)
        guard isPath(targetCanonical, under: r) else { continue }
        if best == nil || r.count > best!.count {
            best = r
        }
    }
    return best
}

// MARK: - AX Helpers

// All reads run on the command thread. A failed child read invalidates only
// scans that span it. Only kAXErrorAPIDisabled latches axApiDisabled and stops polling.
private(set) var axApiDisabled = false
private(set) var axReadFailures = 0
private(set) var lastAxReadFailureDetail: String? = nil
private var axFailureScopeDepth = 0
let kGeminiRootRetryDelayUs: UInt32 = 80_000

func withAXFailureTracking<T>(_ body: () -> T) -> T {
    if axFailureScopeDepth == 0 { lastAxReadFailureDetail = nil }
    axFailureScopeDepth += 1
    defer { axFailureScopeDepth -= 1 }
    return body()
}

func isAxReadFailure(_ err: AXError, attribute: String? = nil) -> Bool {
    switch err {
    case .cannotComplete, .invalidUIElement:
        return true
    case .failure:
        // AppKit/SwiftUI can return kAXErrorFailure (-25200) for an unset identifier.
        return attribute != kAXIdentifierAttribute
    default:
        return false
    }
}

func axReadSucceeded(_ err: AXError, attribute: String? = nil) -> Bool {
    if err == .apiDisabled { axApiDisabled = true }
    if isAxReadFailure(err, attribute: attribute) {
        axReadFailures += 1
        if lastAxReadFailureDetail == nil {
            lastAxReadFailureDetail = "\(attribute ?? "action"):\(err.rawValue)"
        }
    }
    return err == .success
}

private func axCopyAttributeRaw(_ el: AXUIElement, _ name: String) -> (error: AXError, value: AnyObject?) {
    guard !axApiDisabled else { return (.apiDisabled, nil) }
    let err: AXError
    let val: AnyObject?
    #if AX_HELPER_SELF_TEST
    if let fixture = testAX {
        (err, val) = fixture.readRaw(el, name)
    } else {
        var raw: AnyObject?
        err = AXUIElementCopyAttributeValue(el, name as CFString, &raw)
        val = err == .success ? raw : nil
    }
    #else
    var raw: AnyObject?
    err = AXUIElementCopyAttributeValue(el, name as CFString, &raw)
    val = err == .success ? raw : nil
    #endif
    if err == .apiDisabled { axApiDisabled = true }
    return (err, val)
}

func axAttr(_ el: AXUIElement, _ name: String, geminiRoot: Bool = false,
            rootRetryDelayUs: UInt32 = kGeminiRootRetryDelayUs) -> AnyObject? {
    guard !axApiDisabled else { return nil }
    var result = axCopyAttributeRaw(el, name)
    if geminiRoot && result.error == .cannotComplete {
        if rootRetryDelayUs > 0 { usleep(rootRetryDelayUs) }
        if !axApiDisabled {
            result = axCopyAttributeRaw(el, name)
        }
    }
    return axReadSucceeded(result.error, attribute: name) ? result.value : nil
}

func axString(_ el: AXUIElement, _ name: String) -> String {
    return axAttr(el, name) as? String ?? ""
}

func parseAXBool(_ raw: AnyObject?) -> Bool? {
    guard let raw = raw else { return nil }
    if let b = raw as? Bool { return b }
    if let n = raw as? NSNumber { return n.boolValue }
    return nil
}

func axBool(_ el: AXUIElement, _ name: String) -> Bool? {
    return parseAXBool(axAttr(el, name))
}

func axActions(_ el: AXUIElement) -> [String] {
    guard !axApiDisabled else { return [] }
    #if AX_HELPER_SELF_TEST
    if let fixture = testAX { return fixture.actions(el) }
    #endif
    var names: CFArray?
    if axReadSucceeded(AXUIElementCopyActionNames(el, &names)), let arr = names as? [String] {
        return arr
    }
    return []
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    return axAttr(el, kAXChildrenAttribute) as? [AXUIElement] ?? []
}

func asAXUIElement(_ obj: AnyObject?) -> AXUIElement? {
    guard let obj = obj, CFGetTypeID(obj) == AXUIElementGetTypeID() else { return nil }
    return (obj as! AXUIElement)
}

func asAXValue(_ obj: AnyObject?) -> AXValue? {
    guard let obj = obj, CFGetTypeID(obj) == AXValueGetTypeID() else { return nil }
    return (obj as! AXValue)
}

func axFrame(_ el: AXUIElement) -> CGRect? {
    var pt = CGPoint.zero
    var sz = CGSize.zero
    guard let pVal = asAXValue(axAttr(el, kAXPositionAttribute)),
          let sVal = asAXValue(axAttr(el, kAXSizeAttribute)) else { return nil }
    guard AXValueGetValue(pVal, .cgPoint, &pt),
          AXValueGetValue(sVal, .cgSize, &sz) else { return nil }
    return CGRect(origin: pt, size: sz)
}

func takeAXNode(_ remaining: inout Int) -> Bool {
    guard remaining > 0, !axApiDisabled else { return false }
    remaining -= 1
    return true
}

enum AXVisit { case descend, skipChildren, stop }

// True means this scan was incomplete. A visitor's deliberate early stop is complete.
@discardableResult
func walkAX(_ root: AXUIElement, maxDepth: Int,
            visit: (AXUIElement, Int) -> AXVisit) -> Bool {
    return withAXFailureTracking {
        var remaining = kMaxAXNodes
        var truncated = false
        let failures = axReadFailures
        func walk(_ el: AXUIElement, _ depth: Int) -> Bool {
            guard takeAXNode(&remaining) else {
                truncated = true
                return false
            }
            switch visit(el, depth) {
            case .stop: return false
            case .skipChildren: return true
            case .descend:
                if depth < maxDepth {
                    for child in axChildren(el) {
                        if !walk(child, depth + 1) { return false }
                    }
                }
                return true
            }
        }
        _ = walk(root, 0)
        return truncated || axApiDisabled || axReadFailures != failures
    }
}

private func axSearch(_ el: AXUIElement, maxDepth: Int,
                      pred: (AXUIElement) -> Bool) -> (match: AXUIElement?, truncated: Bool) {
    var found: AXUIElement?
    let truncated = walkAX(el, maxDepth: maxDepth) { node, _ in
        if !pred(node) { return .descend }
        found = node
        return .stop
    }
    return (found, truncated)
}

func axFind(_ el: AXUIElement, maxDepth: Int = kDefaultMaxAXDepth, pred: (AXUIElement) -> Bool) -> AXUIElement? {
    return axSearch(el, maxDepth: maxDepth, pred: pred).match
}

// Window controls never require materializing virtualized conversation rows.
private func searchOutsideOutline(_ root: AXUIElement, maxDepth: Int,
                                  matches: (AXUIElement, String) -> Bool) -> (match: AXUIElement?, truncated: Bool) {
    let failures = axReadFailures
    var match: AXUIElement?
    let truncated = walkAX(root, maxDepth: maxDepth) { node, _ in
        let role = axString(node, kAXRoleAttribute)
        guard !axApiDisabled, failures == axReadFailures else { return .stop }
        if matches(node, role) {
            match = node
            return .stop
        }
        return role == "AXOutline" ? .skipChildren : .descend
    }
    return truncated ? (nil, true) : (match, false)
}

private func axPerformAction(_ el: AXUIElement, _ action: String) -> AXError {
    guard !axApiDisabled else { return .cannotComplete }
    #if AX_HELPER_SELF_TEST
    let err = testAX?.perform(el, action) ?? AXUIElementPerformAction(el, action as CFString)
    #else
    let err = AXUIElementPerformAction(el, action as CFString)
    #endif
    if err == .apiDisabled { axApiDisabled = true }
    return err
}

@discardableResult
func axPress(_ el: AXUIElement) -> AXError {
    return axPerformAction(el, kAXPressAction)
}

private func axSetValue(_ el: AXUIElement, _ value: CFTypeRef) -> AXError {
    guard !axApiDisabled else { return .apiDisabled }
    #if AX_HELPER_SELF_TEST
    let err = testAX?.setValue(el, value) ?? AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, value)
    #else
    let err = AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, value)
    #endif
    if err == .apiDisabled { axApiDisabled = true }
    return err
}

@discardableResult
func axCancel(_ el: AXUIElement) -> AXError {
    return axPerformAction(el, kAXCancelAction)
}

func waitUntil(timeoutSec: Double, intervalMs: UInt32 = kDefaultPollIntervalMs, _ cond: () -> Bool) -> Bool {
    let deadline = ProcessInfo.processInfo.systemUptime + timeoutSec
    while !axApiDisabled {
        let lastPoll = ProcessInfo.processInfo.systemUptime >= deadline
        if cond() { return !axApiDisabled }
        if lastPoll { break }
        usleep(intervalMs * 1000)
    }
    return false
}

// MARK: - Process Helper (Strictly Background, No Window Raising)

func runProcess(_ path: String, _ args: [String]) -> Int32 {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    do {
        try p.run()
        p.waitUntilExit()
        return p.terminationStatus
    } catch {
        return -1
    }
}

// MARK: - Gemini Window Helpers

func getGeminiApp() -> NSRunningApplication? {
    return NSRunningApplication.runningApplications(withBundleIdentifier: kGeminiBundleID).first
}

func ensureGeminiRunning() -> NSRunningApplication? {
    if let app = getGeminiApp() {
        return app
    }
    guard FileManager.default.fileExists(atPath: kGeminiAppPath) else { return nil }
    // -g 后台启动不激活，-j 隐藏启动不弹出窗口
    _ = runProcess("/usr/bin/open", ["-g", "-j", "-a", kGeminiAppPath])
    _ = waitUntil(timeoutSec: kAppLaunchTimeoutSec, intervalMs: 250) { getGeminiApp() != nil }
    usleep(800_000)
    return getGeminiApp()
}

func getMainWindow(_ axApp: AXUIElement) -> AXUIElement? {
    let windows = axAttr(axApp, kAXWindowsAttribute, geminiRoot: true) as? [AXUIElement] ?? []
    let candidates = windows.filter { w in
        let sub = axString(w, kAXSubroleAttribute)
        let id = axString(w, kAXIdentifierAttribute)
        if sub != "AXStandardWindow" || id == "open-panel" { return false }
        if let f = axFrame(w), f.height < kMainWindowMinHeight { return false }
        return true
    }
    if let main = candidates.first(where: { let t = axString($0, kAXTitleAttribute); return t == "Gemini" || t.hasPrefix("Gemini -") || t.hasPrefix("Gemini –") }) {
        return main
    }
    return candidates.first
}

func isScreenLocked() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else { return true }
    if let onConsole = dict[kCGSessionOnConsoleKey] as? Bool, !onConsole { return true }
    if let onConsoleNum = dict[kCGSessionOnConsoleKey] as? NSNumber, !onConsoleNum.boolValue { return true }
    if let locked = dict["CGSSessionScreenIsLocked"] as? Bool { return locked }
    if let num = dict["CGSSessionScreenIsLocked"] as? NSNumber { return num.boolValue }
    return false
}

func isDisplayAsleep() -> Bool {
    return CGDisplayIsAsleep(CGMainDisplayID()) != 0
}

func screenDiagnostic() -> JSONResult {
    let locked = isScreenLocked()
    let asleep = isDisplayAsleep()
    return JSONResult(
        ok: !locked && !asleep, code: locked || asleep ? 11 : 0,
        error: locked ? "屏幕已锁定" : (asleep ? "显示器已休眠" : nil),
        screen_locked: locked, display_asleep: asleep, password_required: locked,
        window_unavailable_reason: locked ? "screen_locked" : (asleep ? "display_asleep" : nil)
    )
}

// Only dispatch may create a new window.
func ensureMainWindow(_ axApp: AXUIElement) -> AXUIElement? {
    if let window = getMainWindow(axApp) { return window }
    let screen = screenDiagnostic()
    guard screen.ok else { return nil }
    var created = false
    if let mb = asAXUIElement(axAttr(axApp, kAXMenuBarAttribute)) {
        let openTitles = Set(["打开应用", "Open App", "Open Gemini"])
        if let openItem = axFind(mb, maxDepth: 4, pred: { openTitles.contains(axString($0, kAXTitleAttribute)) }) {
            axPress(openItem)
            created = waitUntil(timeoutSec: kWindowAppearTimeoutSec, intervalMs: 120) { getMainWindow(axApp) != nil }
        }
    }
    if !created && !axApiDisabled {
        _ = runProcess("/usr/bin/open", ["-g", "googlegemini://newchat"])
        _ = waitUntil(timeoutSec: 8.0, intervalMs: 150) { getMainWindow(axApp) != nil }
    }

    return getMainWindow(axApp)
}

func contentScope(_ mw: AXUIElement, windowDepth: Int = 18) -> (root: AXUIElement, depth: Int) {
    if let content = findContentContainer(mw) { return (content, windowDepth - 4) }
    return (mw, windowDepth)
}

private func searchContent(_ mw: AXUIElement, windowDepth: Int = 18,
                           matches: (AXUIElement, String) -> Bool) -> (match: AXUIElement?, truncated: Bool) {
    return withAXFailureTracking {
        let failures = axReadFailures
        let (root, depth) = contentScope(mw, windowDepth: windowDepth)
        guard !axApiDisabled, failures == axReadFailures else { return (nil, true) }
        return searchOutsideOutline(root, maxDepth: depth, matches: matches)
    }
}

private func findInContent(_ mw: AXUIElement, windowDepth: Int = 18,
                           preferred: (AXUIElement, String) -> Bool, fallback: (AXUIElement, String) -> Bool) -> AXUIElement? {
    return withAXFailureTracking {
        let failures = axReadFailures
        let (root, depth) = contentScope(mw, windowDepth: windowDepth)
        guard !axApiDisabled, failures == axReadFailures else { return nil }
        func search(_ root: AXUIElement, depth: Int) -> (match: AXUIElement?, truncated: Bool) {
            let first = searchOutsideOutline(root, maxDepth: depth, matches: preferred)
            if first.match != nil || first.truncated { return first }
            return searchOutsideOutline(root, maxDepth: depth, matches: fallback)
        }
        let scoped = search(root, depth: depth)
        if scoped.match != nil || scoped.truncated || root === mw { return scoped.match }
        return search(mw, depth: windowDepth).match
    }
}

func findComposerTextArea(_ mw: AXUIElement) -> AXUIElement? {
    let matchPreferred: (AXUIElement, String) -> Bool = { el, role in
        guard role == "AXTextArea" else { return false }
        let desc = axString(el, kAXDescriptionAttribute)
        let normDesc = desc.replacingOccurrences(of: "’", with: "'").lowercased()
        let help = axString(el, kAXHelpAttribute)
        return desc.contains("分配任务") || desc.contains("接下来做什么") || desc.contains("问问") ||
               normDesc.contains("assign") || normDesc.contains("ask") || normDesc.contains("what's next") ||
               help.contains("Gemini")
    }
    return findInContent(mw, windowDepth: 20, preferred: matchPreferred, fallback: { _, role in role == "AXTextArea" })
}

func findStopButton(_ mw: AXUIElement) -> (match: AXUIElement?, truncated: Bool) {
    return searchContent(mw) { el, role in
        role == "AXButton" && axString(el, kAXIdentifierAttribute) == "stop_button"
    }
}

func hasStopButton(_ mw: AXUIElement) -> Bool? {
    let scan = findStopButton(mw)
    if scan.match != nil { return true }
    return scan.truncated ? nil : false
}

func findSendButton(_ mw: AXUIElement) -> AXUIElement? {
    return searchContent(mw) { el, _ in axString(el, kAXIdentifierAttribute) == "send_button" }.match
}

func findFolderButton(_ mw: AXUIElement) -> AXUIElement? {
    return searchContent(mw, windowDepth: 15) { el, role in
        guard role == "AXButton" else { return false }
        let d = axString(el, kAXDescriptionAttribute)
        return (d == "文件夹" || d == "Folders" || d == "Folder") &&
            !axString(el, kAXIdentifierAttribute).hasPrefix("sidebar.conversation.")
    }.match
}

func findTaskModeButton(_ mw: AXUIElement) -> AXUIElement? {
    return searchContent(mw, windowDepth: 15) { el, _ in
        axString(el, kAXIdentifierAttribute) == "chat-input-mode-assign"
    }.match
}

private func searchFolderChip(_ mw: AXUIElement, matches: (AXUIElement) -> Bool) -> (match: AXUIElement?, truncated: Bool) {
    return searchContent(mw, windowDepth: 15) { el, role in role == "AXButton" && matches(el) }
}

func findRemoveFolderButton(_ mw: AXUIElement) -> (match: AXUIElement?, truncated: Bool) {
    return searchFolderChip(mw) { el in
        let h = axString(el, kAXHelpAttribute)
        let d = axString(el, kAXDescriptionAttribute)
        return h == "移除此选择" || h == "Remove this selection" || (d == "移除" && h.contains("选择"))
    }
}

// The chip exposes only a basename. It must identify this exact authorized root.
func hasUniqueFolderBasename(mount: String, roots: [String]) -> Bool {
    let name = (mount as NSString).lastPathComponent
    guard !name.isEmpty, roots.contains(mount) else { return false }
    return !roots.contains { $0 != mount && ($0 as NSString).lastPathComponent == name }
}

func hasExactFolderChip(_ mw: AXUIElement, mount: String, roots: [String]? = nil) -> Bool? {
    guard hasUniqueFolderBasename(mount: mount, roots: roots ?? readAuthorizedConnectedFolders()) else { return false }
    let expectedName = (mount as NSString).lastPathComponent
    let remove = findRemoveFolderButton(mw)
    guard remove.match != nil else { return remove.truncated ? nil : false }
    let chip = searchFolderChip(mw) { el in
        let d = axString(el, kAXDescriptionAttribute)
        let h = axString(el, kAXHelpAttribute)
        return d == expectedName && h == expectedName
    }
    if chip.match != nil { return true }
    return chip.truncated ? nil : false
}

func isInTaskMode(_ mw: AXUIElement) -> Bool {
    if findFolderButton(mw) != nil { return true }
    if findRemoveFolderButton(mw).match != nil { return true }
    if let ta = findComposerTextArea(mw) {
        let d = axString(ta, kAXDescriptionAttribute)
        if d.contains("分配任务") || d.lowercased().contains("assign") || d.lowercased().contains("task") {
            return true
        }
    }
    if let btn = findTaskModeButton(mw) {
        let h = axString(btn, kAXHelpAttribute)
        if h.contains("切换到对话") || h.lowercased().contains("switch to chat") {
            return true
        }
    }
    return false
}

// MARK: - Sidebar & Conversation Selection

struct SidebarConvItem {
    var id: String
    var desc: String
    var element: AXUIElement
    var selected: Bool? = nil
}

func findSplitGroupChildren(_ mw: AXUIElement) -> [AXUIElement] {
    guard let split = searchOutsideOutline(mw, maxDepth: 4, matches: { _, role in role == "AXSplitGroup" }).match else {
        return []
    }
    return axChildren(split)
}

func findSplitGroupPanes(_ mw: AXUIElement) -> [AXUIElement] {
    // AXSplitGroup 子节点为 [Sidebar AXGroup, AXSplitter, Content AXGroup]；
    // 过滤掉 AXSplitter，避免把分割线误当成内容区容器（否则 ?? mw 兜底不生效且 stop_button 检测恒为 false）。
    return findSplitGroupChildren(mw).filter { axString($0, kAXRoleAttribute) != "AXSplitter" }
}

private func isSidebarMarker(_ el: AXUIElement) -> Bool {
    return axString(el, kAXRoleAttribute) == "AXOutline" ||
           axString(el, kAXIdentifierAttribute) == "sidebar_toggle"
}

func isSinglePaneContent(sidebarMatchFound: Bool, scanTruncated: Bool) -> Bool {
    return !sidebarMatchFound && !scanTruncated
}

func findSidebarContainer(_ mw: AXUIElement) -> AXUIElement? {
    let panes = findSplitGroupPanes(mw)
    if panes.count >= 2 { return panes[0] }
    if let first = panes.first,
       axSearch(first, maxDepth: 4, pred: isSidebarMarker).match != nil {
        return first
    }
    return nil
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

private func sidebarScanRoots(_ mw: AXUIElement) -> (roots: [AXUIElement], depth: Int)? {
    let failures = axReadFailures
    let scope = sidebarScope(mw)
    guard !axApiDisabled, failures == axReadFailures else { return nil }
    // Stop at the outline before AXChildren snapshots its virtualized, off-screen rows.
    var outline: AXUIElement?
    let truncated = walkAX(scope.root, maxDepth: scope.depth) { node, _ in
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
    return sidebarScanRoots(visibleRows: visibleRows, fallback: scope,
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

func selectedConversationIDs(_ items: [SidebarConvItem], allowEmpty: Bool = false) -> Set<String>? {
    guard allowEmpty || !items.isEmpty else { return nil }
    let failures = axReadFailures
    let selected = Set(items.filter { $0.selected ?? isSelected($0) }.map(\.id))
    return axApiDisabled || failures != axReadFailures ? nil : selected
}

func findSidebarConversationById(_ mw: AXUIElement, convId: String) -> SidebarConvItem? {
    guard convId.hasPrefix("sidebar.conversation.") else { return nil }
    return listSidebarConversations(mw, matching: convId)?.first
}

enum SidebarVisibility { case visible, collapsed, unreadable }

func sidebarVisibility(_ mw: AXUIElement) -> SidebarVisibility {
    return withAXFailureTracking {
        let failures = axReadFailures
        guard let (roots, depth) = sidebarScanRoots(mw) else { return .unreadable }
        for root in roots {
            let row = searchOutsideOutline(root, maxDepth: depth) { el, role in
                role == "AXButton" && axString(el, kAXIdentifierAttribute).hasPrefix("sidebar.conversation.")
            }
            if row.truncated { return .unreadable }
            if row.match != nil { return .visible }
        }
        let sidebar = findSidebarContainer(mw)
        let outline = searchOutsideOutline(sidebar ?? mw, maxDepth: sidebar == nil ? 14 : 10) { el, role in
            role == "AXOutline" && (axFrame(el).map { $0.width > 1 } ?? true)
        }
        guard !outline.truncated, failures == axReadFailures else { return .unreadable }
        if outline.match != nil { return .visible }
        if let sidebar, findSplitGroupPanes(mw).count >= 2, axFrame(sidebar).map({ $0.width > 1 }) ?? true {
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

func isSelected(_ item: SidebarConvItem) -> Bool {
    let state = isElementOrRowSelected(item.element)
    return state.btnSelected || state.btnValueSelected || state.parentRowSelected
}

func selectedWindow(_ axApp: AXUIElement, convId: String) -> AXUIElement? {
    guard let w = getMainWindow(axApp),
          let current = findSidebarConversationById(w, convId: convId),
          current.selected ?? isSelected(current) else { return nil }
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
    return items.contains { $0.id != expectedConvId && ($0.selected ?? isSelected($0)) }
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
        guard let current = findSidebarConversationById(window, convId: item.id) else { return nil }
        return current.selected ?? isSelected(current)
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
                press = (fresh.selected ?? isSelected(fresh)) ? .success : axPress(fresh.element)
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
    if let position, position > 0 {
        guard let sample = scrollAndRead(0) else { return result }
        top = sample
    }
    if top.state.isEmpty {
        guard items.isEmpty else { return result }
        let reads = axReadFailures
        result.complete = (!result.scrolled || readSidebarScrollPos(top.window) == 0) &&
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
) -> (ok: Bool, changed: Bool, availableModels: [String], error: String?) {
    let target = targetModel.trimmingCharacters(in: .whitespacesAndNewlines)
    let startModel: String
    let currentModel = target.isEmpty ? nil : readCurrentModelName(axApp)
    switch modelSelectionPreflight(currentModel: currentModel, targetModel: target) {
    case .keepCurrent:
        return (true, false, [], nil)
    case .unreadable:
        return (false, false, [], "无法读取当前模型选择器")
    case .cycleFrom(let current):
        startModel = current
    }
    guard let nextItem = findNextModelMenuItem(axApp) else {
        return (false, false, [], "未在 Gemini 菜单栏找到「下一个模型 / Next Model」菜单项")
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
            return (true, true, available, nil)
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
    return (false, cur != startModel, available, "当前模式/账号无法切换到模型「\(target)」，当前可切换模型：\(avail)")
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
                  isContinueActionButton(btn),
                  belongsToBackupLimitCard(btn),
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

    if let id = convId {
        let prePressFailures = axReadFailures
        guard let selWin = selectedWindow(axApp, convId: id),
              let freshTa = findComposerTextArea(selWin), CFEqual(ta, freshTa),
              hasStopButton(selWin) == false,
              let freshSend = findSendButton(selWin), CFEqual(sendBtn, freshSend),
              axBool(freshSend, kAXEnabledAttribute) == true,
              !axApiDisabled, prePressFailures == axReadFailures else {
            clearDraftIfUnchanged()
            return (false, "目标会话或发送状态已变化，取消发送")
        }
    } else {
        let prePressFailures = axReadFailures
        let freshWin = getMainWindow(axApp)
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
              prePressCheck?(freshWin) ?? true,
              !axApiDisabled,
              prePressFailures == axReadFailures else {
            clearDraftIfUnchanged()
            return (false, "新对话发送前状态已变化，取消发送")
        }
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

// MARK: - Tool confirmation

private let confirmationPatterns = [
    #"^(?:Run|Do you want to run)\h+([^?？\r\n]+?)\h*[?？]$"#,
    #"^要运行\h*([^?？\r\n]+?)\h*吗\h*[?？]$"#,
].map { try! NSRegularExpression(pattern: $0, options: .caseInsensitive) }

func extractConfirmationToolName(_ text: String) -> String? {
    let title = text.trimmingCharacters(in: .whitespacesAndNewlines)
    for pattern in confirmationPatterns {
        guard let match = pattern.firstMatch(in: title, range: NSRange(title.startIndex..., in: title)),
              let range = Range(match.range(at: 1), in: title) else { continue }
        var name = title[range].trimmingCharacters(in: .whitespaces)
        let quotes: [Character: Character] = ["\"": "\"", "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』"]
        if let first = name.first, let end = quotes[first] {
            guard name.count >= 2, name.last == end else { return nil }
            name = name.dropFirst().dropLast().trimmingCharacters(in: .whitespaces)
        }
        guard !name.isEmpty, !name.contains(where: { quotes[$0] != nil || quotes.values.contains($0) })
        else { return nil }
        return name
    }
    return nil
}

func hasControlChars(_ raw: String) -> Bool {
    return raw.unicodeScalars.contains { scalar in
        let category = scalar.properties.generalCategory
        return category == .control || category == .format
    }
}

private func asciiLowercased(_ raw: String) -> String {
    var out = String.UnicodeScalarView()
    out.reserveCapacity(raw.unicodeScalars.count)
    for scalar in raw.unicodeScalars {
        if scalar.value >= 0x41 && scalar.value <= 0x5A {
            out.append(UnicodeScalar(scalar.value + 32)!)
        } else {
            out.append(scalar)
        }
    }
    return String(out)
}

// Match Python's non-control Unicode \s (Zs/Zl/Zp after rejecting Cc/Cf) plus quote delimiters.
private let toolWhitespace = CharacterSet.whitespacesAndNewlines
    .subtracting(CharacterSet(charactersIn: "\u{200B}"))
private let toolNameTrim = toolWhitespace.union(CharacterSet(charactersIn: "\"'“”‘’「」『』`"))
private let toolNameTrailingTrim = toolNameTrim.union(CharacterSet(charactersIn: "?？"))
private let hostToolPrefix = #"^(?:gemini[-_ ]bus\s*[:/]|mcp__gemini[-_]bus__)"#

private func trimScalars(_ raw: String, leading: CharacterSet, trailing: CharacterSet) -> String {
    var stripped = raw
    while let first = stripped.unicodeScalars.first, leading.contains(first) {
        stripped.unicodeScalars.removeFirst()
    }
    while let last = stripped.unicodeScalars.last, trailing.contains(last) {
        stripped.unicodeScalars.removeLast()
    }
    return stripped
}

func isHostPrefixedToolName(_ raw: String) -> Bool {
    guard !hasControlChars(raw) else { return false }
    let name = asciiLowercased(trimScalars(raw, leading: toolNameTrailingTrim, trailing: toolNameTrailingTrim))
    return name.range(of: hostToolPrefix, options: .regularExpression) != nil
}

func canonicalizeToolName(_ raw: String) -> String {
    guard !hasControlChars(raw) else { return "" }
    let stripped = trimScalars(raw, leading: toolNameTrim, trailing: toolNameTrailingTrim)
    // Match policy.py strictly: ONLY strip gemini-bus prefixes, NEVER third-party mcp__<other>__ prefixes.
    let unprefixed = asciiLowercased(stripped)
        .replacingOccurrences(of: hostToolPrefix, with: "", options: .regularExpression)
    let name = trimScalars(unprefixed, leading: toolNameTrim, trailing: toolNameTrim)
    return name.replacingOccurrences(of: #"[\s-]+"#, with: "_", options: .regularExpression)
}

enum ButtonKind {
    case allowOnce, allow, allowForChat, alwaysAllow, deny, other
}

typealias ButtonText = (title: String, value: String, desc: String, help: String)

func classifyConfirmationButton(id: String, title: String, desc: String, value: String = "", help: String = "",
                                children: [ButtonText] = []) -> ButtonKind {
    func normalize(_ raw: String) -> String {
        return raw.replacingOccurrences(of: "’", with: "'")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression)
            .lowercased()
    }
    func vetoKind(_ raw: String) -> ButtonKind? {
        let s = normalize(raw)
        if s.isEmpty { return nil }
        if s.contains("always allow") || s.contains("allow always") ||
           s.contains("all future") ||
           s.contains("始终允许") || s.contains("总是允许") || s.contains("一直允许") ||
           s.contains("全部允许") || s.contains("一律允许") ||
           s.contains("without asking") || s.contains("无需询问") ||
           s.contains("don't ask again") || s.contains("dont ask again") || s.contains("do not ask again") ||
           s.contains("不再询问") || s.contains("不再提示") ||
           s.contains("permanently") || s.contains("forever") || s.contains("remember") ||
           s.contains("for all") || s.contains("every time") ||
           s.contains("永久") || s.contains("永远") ||
           s.contains("for this project") || s.contains("for this folder") || s.contains("for this workspace") ||
           s.contains("此项目") || s.contains("此文件夹") || s.contains("此工作区") {
            return .alwaysAllow
        }
        if s.contains("for this chat") || s.contains("in this chat") || s.contains("在此对话中") ||
           s.contains("for this session") || s.contains("in this session") ||
           s.contains("在本次会话中") || s.contains("在此会话中") ||
           s.contains("for this conversation") || s.contains("in this conversation") ||
           s.contains("for this thread") || s.contains("in this thread") ||
           s.contains("for session") ||
           s.contains("当前会话") || s.contains("当前对话") ||
           s.contains("本对话") || s.contains("本次对话") || s.contains("此线程") {
            return .allowForChat
        }
        if s.contains("don't allow") || s.contains("dont allow") || s.contains("do not allow") || s.contains("不允许") {
            return .deny
        }
        return nil
    }
    func label(_ raw: String) -> ButtonKind {
        let s = normalize(raw)
        switch s {
        case "allow once", "允许一次": return .allowOnce
        case "allow", "允许": return .allow
        case "allow for this chat", "allow in this chat",
             "allow for this session", "allow in this session", "allow for session",
             "allow for this conversation", "allow in this conversation",
             "allow for this thread", "allow in this thread",
             "在此对话中允许", "在本次会话中允许", "在此会话中允许",
             "本对话允许", "本次对话允许", "此线程允许": return .allowForChat
        case "always allow", "allow always", "始终允许", "总是允许", "一直允许", "全部允许", "一律允许": return .alwaysAllow
        case "don't allow", "dont allow", "do not allow", "deny", "cancel", "不允许", "拒绝", "取消": return .deny
        default:
            if let veto = vetoKind(s) { return veto }
            return .other
        }
    }
    let hasTabStop = id.hasPrefix("tab_stop_")
    let rawIdentifier = hasTabStop ? String(id.dropFirst("tab_stop_".count)) : id
    let normalizedIdentifier = rawIdentifier.replacingOccurrences(of: #"[_-]+"#, with: " ", options: .regularExpression)
    let idKind = label(normalizedIdentifier)
    let labels = [title, desc, value] + children.flatMap { [$0.title, $0.value, $0.desc] }
    let visible = labels.map(normalize).filter { !$0.isEmpty }.map(label)
    // Child help may contradict a visible label, but cannot supply one on its own.
    let childHelp = children.map { normalize($0.help) }.filter { !$0.isEmpty }.map(label)
    let kinds = visible + childHelp + [idKind] + [help].compactMap(vetoKind)
    // An identifier such as tab_stop_Allow may be shared by buttons with broader permissions.
    if kinds.contains(.alwaysAllow) { return .alwaysAllow }
    if kinds.contains(.deny) { return .deny }
    if kinds.contains(.allowForChat) { return .allowForChat }
    // Never approve from AXIdentifier alone when visible label text is empty.
    guard !visible.isEmpty else { return .other }
    if visible.contains(.other) || childHelp.contains(.other) { return .other }
    if hasTabStop && idKind != .allowOnce && idKind != .allow { return .other }
    if visible.contains(.allowOnce) { return .allowOnce }
    return visible.contains(.allow) ? .allow : .other
}

// A pre-order snapshot. Parent indices tie titles to their own actions, even when a
// scroll view contains many resolved confirmations. Offline fixtures use the same scan.
struct ConfirmationNode {
    let role: String
    var parent: Int? = nil
    var text = ""
    var kind: ButtonKind = .other
    var enabled = false
    var element: AXUIElement? = nil
}

struct PendingCard {
    let name: String
    let canonical: String
    let excerpt: String
    let button: ConfirmationNode
}

private let kMaxCardAncestorDepth = 3
private let kMaxButtonBarClimbHops = 2

func isDangerousConfirmationText(_ text: String, titleOnly: Bool = false) -> Bool {
    let norm = text.replacingOccurrences(of: "’", with: "'")
        .trimmingCharacters(in: .whitespacesAndNewlines)
        .lowercased()
    if norm.isEmpty { return false }
    let phrases = [
        "start local mcp server",
        "启动本地 mcp 服务器",
        "启动本地mcp服务器",
        "run command",
        "运行命令",
        "allow access to",
        "允许访问",
        "allow gemini to use",
        "允许 gemini 使用",
        "允许gemini使用",
        "network access",
        "网络访问",
        "let gemini take this action",
        "让 gemini 执行此操作",
        "always allow",
        "始终允许",
    ]
    // A turn's prose may mention these actions. Require a title-like label
    // when testing sibling static text next to a card with its own heading.
    if titleOnly && !norm.hasSuffix("?") && !norm.hasSuffix("？") {
        return phrases.contains { norm.hasPrefix($0) }
    }
    return phrases.contains { norm.contains($0) }
}

// Preserve warnings from any AX attribute. A secondary tool title cannot
// supply or change the identity established by the first non-empty label.
func resolveConfirmationText(_ labels: [String]) -> String? {
    let texts = labels.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
    if let warning = texts.first(where: { isDangerousConfirmationText($0) }) { return warning }
    guard let first = texts.first else { return "" }
    for other in texts.dropFirst() where other != first {
        guard let name = extractConfirmationToolName(other) else { continue }
        guard let primary = extractConfirmationToolName(first),
              canonicalizeToolName(primary) == canonicalizeToolName(name) else { return nil }
    }
    return first
}

func liveConfirmationCards(_ nodes: [ConfirmationNode]) -> [PendingCard] {
    func isContainerRole(_ role: String) -> Bool {
        return role == "AXGroup" || role == "AXSheet" || role == "AXCell" || role == "AXLayoutArea"
    }
    func isBoundaryRole(_ role: String) -> Bool {
        return role == "AXScrollArea" || role == "AXSplitGroup" || role == "AXWindow"
    }
    func containerAncestors(of index: Int, limit: Int) -> [(container: Int, depth: Int)] {
        var result: [(Int, Int)] = []
        var parent = nodes[index].parent
        var depth = 0
        while let i = parent {
            if isBoundaryRole(nodes[i].role) { return result }
            if isContainerRole(nodes[i].role) {
                depth += 1
                if depth > limit { return result }
                result.append((i, depth))
            }
            parent = nodes[i].parent
        }
        return result
    }
    func isInsideButton(_ index: Int) -> Bool {
        var cur = nodes[index].parent
        while let p = cur {
            if nodes[p].role == "AXButton" { return true }
            cur = nodes[p].parent
        }
        return false
    }
    func isDescendant(_ index: Int, of ancestor: Int) -> Bool {
        var cur = nodes[index].parent
        while let p = cur {
            if p == ancestor { return true }
            cur = nodes[p].parent
        }
        return false
    }

    // Only an empty heading consumes its children as the title. Otherwise
    // distinct child labels must still pass the card's conflict checks.
    var headingChildTexts: [Int: [String]] = [:]
    for index in nodes.indices {
        if nodes[index].role == "AXStaticText",
           let parent = nodes[index].parent,
           nodes[parent].role == "AXHeading",
           nodes[parent].text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let trimmed = nodes[index].text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                headingChildTexts[parent, default: []].append(trimmed)
            }
        }
    }
    func effectiveHeadingText(_ index: Int) -> String {
        let own = nodes[index].text.trimmingCharacters(in: .whitespacesAndNewlines)
        if !own.isEmpty { return own }
        return (headingChildTexts[index] ?? []).joined(separator: " ")
    }

    // Collect buttons (within tight depth), ALL headings (matching or non-matching), and ALL non-button texts per container.
    var containerButtons: [Int: [(index: Int, node: ConfirmationNode, depth: Int)]] = [:]
    var containerHeadings: [Int: [(index: Int, text: String, depth: Int)]] = [:]
    var containerTexts: [Int: [(index: Int, text: String, isHeading: Bool, depth: Int)]] = [:]
    var disabledButtons: [Int: (hasDeny: Bool, hasAllow: Bool)] = [:]

    for index in nodes.indices {
        let node = nodes[index]
        if node.role == "AXButton", !node.enabled, node.kind != .other, let parent = node.parent {
            var state = disabledButtons[parent] ?? (false, false)
            if node.kind == .deny {
                state.hasDeny = true
            } else {
                state.hasAllow = true
            }
            disabledButtons[parent] = state
        } else if node.role == "AXButton", node.enabled, node.kind != .other {
            for (c, d) in containerAncestors(of: index, limit: kMaxCardAncestorDepth) {
                containerButtons[c, default: []].append((index, node, d))
            }
        } else if node.role == "AXHeading", !isInsideButton(index) {
            let text = effectiveHeadingText(index)
            for (c, d) in containerAncestors(of: index, limit: kDefaultMaxAXDepth) {
                containerHeadings[c, default: []].append((index, text, d))
                containerTexts[c, default: []].append((index, text, true, d))
            }
        } else if node.role == "AXStaticText", !isInsideButton(index) {
            let text = node.text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { continue }
            let headingChild = node.parent.map { nodes[$0].role == "AXHeading" } == true
            if headingChild, let parent = node.parent {
                let own = nodes[parent].text.trimmingCharacters(in: .whitespacesAndNewlines)
                if own.isEmpty || own == text { continue }
            }
            for (c, d) in containerAncestors(of: index, limit: kDefaultMaxAXDepth) {
                containerTexts[c, default: []].append((index, text, headingChild, d))
            }
        }
    }

    // Only groups holding a disabled confirmation pair (.deny + allow-family) count as resolved cards.
    var resolvedGroups = Set<Int>()
    for (holder, state) in disabledButtons where state.hasDeny && state.hasAllow {
        resolvedGroups.insert(holder)
        var cur = holder
        var hops = 0
        while (containerTexts[cur]?.isEmpty ?? true) && hops < kMaxButtonBarClimbHops {
            guard let parent = nodes[cur].parent, isContainerRole(nodes[parent].role) else { break }
            resolvedGroups.insert(parent)
            cur = parent
            hops += 1
        }
    }

    // 1. Broad grants also identify a live holder, but are never clickable in step 3.
    var liveButtonContainers: Set<Int> = []
    for (c, actions) in containerButtons {
        let hasDeny = actions.contains(where: { $0.node.kind == .deny })
        let hasAllow = actions.contains { $0.node.kind != .deny && $0.node.kind != .other }
        if hasDeny && hasAllow {
            liveButtonContainers.insert(c)
        }
    }

    // 2. Keep only MINIMAL live button holders (no strict descendant container already holds a live pair).
    var minimalHolders: [Int] = []
    for c in liveButtonContainers {
        let hasLiveDescendant = liveButtonContainers.contains { other in
            other != c && isDescendant(other, of: c)
        }
        if !hasLiveDescendant {
            minimalHolders.append(c)
        }
    }
    // Newest first (highest index first).
    minimalHolders.sort(by: >)

    // 3. Resolve each minimal button holder to its tight card container, stopping immediately at the first
    // container holding non-button content (so we never climb out into turn/message wrapper groups).
    struct CandidateCard {
        let cardIdx: Int
        let hasHeading: Bool
        let card: PendingCard
    }
    var surviving: [Int: CandidateCard] = [:]
    var usedCardContainers: Set<Int> = []

    for bh in minimalHolders {
        var card: Int? = nil
        var cur = bh
        var hops = 0
        while true {
            if !(containerTexts[cur]?.isEmpty ?? true) {
                card = cur
                break
            }
            guard hops < kMaxButtonBarClimbHops else { break }
            guard let parentContainer = containerAncestors(of: cur, limit: 1).first?.container else { break }
            cur = parentContainer
            hops += 1
        }
        guard let cardIdx = card, usedCardContainers.insert(cardIdx).inserted else { continue }

        // Refuse any container that spans multiple distinct live button holders.
        let holderCount = minimalHolders.filter { $0 == cardIdx || isDescendant($0, of: cardIdx) }.count
        guard holderCount == 1 else { continue }

        // Verify the allow + deny buttons belong directly within this tight card container.
        guard let actions = containerButtons[cardIdx],
              actions.contains(where: { $0.node.kind == .deny }) else { continue }
        let allowOnceButtons = actions.filter { $0.node.kind == .allowOnce }
        let allowButtons = actions.filter { $0.node.kind == .allow }
        let buttonEntry: (index: Int, node: ConfirmationNode, depth: Int)
        if allowOnceButtons.count == 1 {
            buttonEntry = allowOnceButtons[0]
        } else if allowOnceButtons.isEmpty && allowButtons.count == 1 {
            buttonEntry = allowButtons[0]
        } else {
            continue
        }
        guard let firstButtonIdx = actions.map(\.index).min() else { continue }

        let headings = containerHeadings[cardIdx] ?? []
        let texts = containerTexts[cardIdx] ?? []
        guard let firstContent = texts.first else { continue }

        let headerIdx: Int
        let headerText: String

        if headings.count > 1 {
            // Multiple headings (matching or non-matching) inside candidate card -> ambiguous, fail closed.
            continue
        } else if headings.count == 1 {
            let h = headings[0]
            // Genuine card header must be within tight depth, before buttons, and the primary (first) content node.
            guard h.depth <= kMaxCardAncestorDepth,
                  h.index < firstButtonIdx,
                  firstContent.index == h.index,
                  !isDangerousConfirmationText(h.text) else { continue }
            // No other text inside the card may look like a second confirmation title or dangerous card prompt.
            let hasConflictingText = texts.dropFirst().contains { entry in
                extractConfirmationToolName(entry.text) != nil ||
                isDangerousConfirmationText(entry.text, titleOnly: !entry.isHeading)
            }
            guard !hasConflictingText else { continue }
            headerIdx = h.index
            headerText = h.text
        } else {
            // Tightly scoped fallback when SwiftUI exposes the card title as a direct-child AXStaticText (no AXHeading).
            guard !firstContent.isHeading,
                  nodes[firstContent.index].parent == cardIdx,
                  firstContent.index < firstButtonIdx,
                  !isDangerousConfirmationText(firstContent.text) else { continue }
            // No other text inside the card may look like a second confirmation title or dangerous card prompt.
            let hasConflictingText = texts.dropFirst().contains { entry in
                extractConfirmationToolName(entry.text) != nil || isDangerousConfirmationText(entry.text)
            }
            guard !hasConflictingText else { continue }
            headerIdx = firstContent.index
            headerText = firstContent.text
        }

        guard let name = extractConfirmationToolName(headerText) else { continue }

        var excerpt = String(headerText.prefix(256))
        for entry in texts where entry.index > headerIdx {
            if excerpt.count >= 256 { break }
            if entry.text != headerText {
                excerpt += (" " + entry.text.prefix(255)).prefix(256 - excerpt.count)
            }
        }
        surviving[bh] = CandidateCard(
            cardIdx: cardIdx,
            hasHeading: !headings.isEmpty,
            card: PendingCard(
                name: name,
                canonical: canonicalizeToolName(name),
                excerpt: excerpt,
                button: buttonEntry.node
            )
        )
    }

    func branchUnder(_ index: Int, ancestor: Int) -> Int? {
        var cur = index
        while let parent = nodes[cur].parent {
            if parent == ancestor {
                return cur != index && isContainerRole(nodes[cur].role) ? cur : nil
            }
            cur = parent
        }
        return nil
    }

    // 4. Ancestor anti-spoofing inspection. Iterate to fixed point so a sibling live holder
    // rejected by its own wrapper also fails closed any candidate sharing an ancestor with it.
    var changed = true
    while changed {
        changed = false
        let validCardContainers = Set(surviving.values.map(\.cardIdx))
        for bh in minimalHolders {
            guard let candidate = surviving[bh] else { continue }
            let cardIdx = candidate.cardIdx
            var rejected = false
            ancLoop: for (anc, _) in containerAncestors(of: cardIdx, limit: 2) {
                let otherHolders = minimalHolders.filter { $0 != bh && ($0 == anc || isDescendant($0, of: anc)) }
                if otherHolders.contains(where: { surviving[$0] == nil }) {
                    rejected = true
                    break ancLoop
                }
                let siblings = (containerTexts[anc] ?? []).filter {
                    $0.depth <= kMaxCardAncestorDepth && !isDescendant($0.index, of: cardIdx)
                }
                // Exclude only prior message branches inside AXScrollArea.
                var priorTurns = Set<Int>()
                if let parent = nodes[anc].parent, nodes[parent].role == "AXScrollArea" {
                    for entry in siblings where entry.depth >= 2 && entry.index < cardIdx {
                        if let branch = branchUnder(entry.index, ancestor: anc),
                           branch != cardIdx, !isDescendant(cardIdx, of: branch) {
                            priorTurns.insert(branch)
                        }
                    }
                }
                for entry in siblings {
                    let inOtherValidCard = validCardContainers.contains { otherCard in
                        otherCard != cardIdx && !isDescendant(cardIdx, of: otherCard) &&
                        isDescendant(entry.index, of: otherCard)
                    }
                    if inOtherValidCard {
                        if isDangerousConfirmationText(entry.text) {
                            rejected = true
                            break ancLoop
                        }
                        continue
                    }
                    if entry.depth >= 2 && entry.index < cardIdx {
                        let group = nodes[entry.index].parent
                        let branch = branchUnder(entry.index, ancestor: anc)
                        let inResolved = (group.map { !isDescendant(cardIdx, of: $0) && resolvedGroups.contains($0) } ?? false) ||
                            (branch.map { !isDescendant(cardIdx, of: $0) && resolvedGroups.contains($0) } ?? false)
                        let inPriorTurn = priorTurns.count >= 2 &&
                            (branch.map { !isDescendant(cardIdx, of: $0) && priorTurns.contains($0) } ?? false)
                        if inResolved || inPriorTurn { continue }
                    }
                    if !candidate.hasHeading {
                        if entry.isHeading || isDangerousConfirmationText(entry.text) {
                            rejected = true
                            break ancLoop
                        }
                    } else if extractConfirmationToolName(entry.text) != nil ||
                              isDangerousConfirmationText(entry.text, titleOnly: !entry.isHeading) {
                        rejected = true
                        break ancLoop
                    }
                }
            }
            if rejected {
                surviving.removeValue(forKey: bh)
                changed = true
            }
        }
    }

    // Fail closed if any live confirmation holder in the scanned window was rejected/unverified.
    guard surviving.count == minimalHolders.count else { return [] }
    return minimalHolders.compactMap { surviving[$0]?.card }
}

private func buttonChildLabels(_ el: AXUIElement, remaining: inout Int) -> [ButtonText]? {
    let failures = axReadFailures
    var children: [ButtonText] = []
    func collectButtonChildLabelText(_ parent: AXUIElement, depth: Int) -> Bool {
        for child in axChildren(parent) {
            guard depth < kDefaultMaxAXDepth, takeAXNode(&remaining) else { return false }
            if axString(child, kAXRoleAttribute) == "AXStaticText" {
                children.append((axString(child, kAXTitleAttribute), axString(child, kAXValueAttribute),
                                 axString(child, kAXDescriptionAttribute), axString(child, kAXHelpAttribute)))
            }
            guard collectButtonChildLabelText(child, depth: depth + 1) else { return false }
        }
        return !axApiDisabled && failures == axReadFailures
    }
    return collectButtonChildLabelText(el, depth: 0) ? children : nil
}

func confirmationButtonKind(_ el: AXUIElement, remaining: inout Int) -> ButtonKind? {
    let failures = axReadFailures
    guard let children = buttonChildLabels(el, remaining: &remaining) else { return nil }
    let kind = classifyConfirmationButton(
        id: axString(el, kAXIdentifierAttribute),
        title: axString(el, kAXTitleAttribute),
        desc: axString(el, kAXDescriptionAttribute),
        value: axString(el, kAXValueAttribute),
        help: axString(el, kAXHelpAttribute),
        children: children
    )
    return !axApiDisabled && failures == axReadFailures ? kind : nil
}

// nil denotes an incomplete scan. Never use a partial set to establish uniqueness or idleness.
func pendingCards(in window: AXUIElement) -> [PendingCard]? {
    let failures = axReadFailures
    let content = findContentContainer(window)
    let fallback = (content == nil)
    let roots = content.map { [$0] + windowSheetChildren(window) } ?? [window]
    let sidebar = fallback ? findSidebarContainer(window) : nil
    var nodes: [ConfirmationNode] = []
    var remaining = kMaxAXNodes
    func scan(_ el: AXUIElement, parent: Int?, depth: Int) -> Bool {
        guard depth <= kDefaultMaxAXDepth, takeAXNode(&remaining) else { return false }
        if let sidebar = sidebar, CFEqual(sidebar, el) { return true }
        let role = axString(el, kAXRoleAttribute)
        guard role != "AXOutline" else { return true }
        if fallback && axString(el, kAXIdentifierAttribute).hasPrefix("sidebar.") { return true }
        var node = ConfirmationNode(role: role, parent: parent)
        if role == "AXHeading" || role == "AXStaticText" {
            let labels = [kAXTitleAttribute, kAXValueAttribute, kAXDescriptionAttribute].map { axString(el, $0) }
            guard let text = resolveConfirmationText(labels) else { return false }
            node.text = text
        } else if role == "AXButton" {
            node.enabled = axBool(el, kAXEnabledAttribute) == true
            guard let kind = confirmationButtonKind(el, remaining: &remaining) else { return false }
            node.kind = kind
            if node.enabled {
                node.element = el
            }
        }
        let index = nodes.count
        nodes.append(node)
        // Button descendants have already been consumed as labels, never as independent actions.
        guard role != "AXButton" else { return true }
        for child in axChildren(el) {
            guard scan(child, parent: index, depth: depth + 1) else { return false }
        }
        return true
    }
    for root in roots {
        guard scan(root, parent: nil, depth: 0) else { return nil }
    }
    guard !axApiDisabled, failures == axReadFailures else { return nil }
    return liveConfirmationCards(nodes)
}

func isExactToolName(_ name: String) -> Bool {
    guard !name.isEmpty else { return false }
    let forbidden = CharacterSet(charactersIn: "*?？[]")
    guard name.rangeOfCharacter(from: forbidden) == nil else { return false }
    return name == canonicalizeToolName(name)
}

func approvedCard(_ cards: [PendingCard], tools: Set<String>,
                  denyHostPrefixed: Bool = false, requireHostPrefixed: Bool = false) -> PendingCard? {
    guard cards.count == 1, let card = cards.first, isExactToolName(card.canonical),
          !(denyHostPrefixed && isHostPrefixedToolName(card.name)),
          (!requireHostPrefixed || isHostPrefixedToolName(card.name)),
          tools.contains(card.canonical), card.button.enabled,
          card.button.kind == .allowOnce || card.button.kind == .allow else { return nil }
    return card
}

enum ToolApprovalAttempt: Equatable {
    case rejected
    case allowed(String)
    case pressFailed(tool: String, error: AXError)
}

private func mayHavePressedAllow(_ error: AXError) -> Bool {
    return error == .cannotComplete || error == .failure
}

private func buttonDismissalState(_ button: AXUIElement) -> Bool? {
    let enabled = axCopyAttributeRaw(button, kAXEnabledAttribute)
    switch enabled.error {
    case .invalidUIElement, .noValue, .attributeUnsupported:
        return true
    case .success:
        if parseAXBool(enabled.value) != true { return true }
    default:
        return nil
    }
    let parent = axCopyAttributeRaw(button, kAXParentAttribute)
    switch parent.error {
    case .invalidUIElement, .noValue, .attributeUnsupported:
        return true
    case .success:
        return asAXUIElement(parent.value) == nil
    default:
        return nil
    }
}

func toolCardDismissed(_ card: PendingCard, after cards: [PendingCard]) -> Bool {
    guard let button = card.button.element, !axApiDisabled else { return false }
    // An unverified second holder also makes the card scan return an empty list.
    guard buttonDismissalState(button) == true, !axApiDisabled else { return false }
    return !cards.contains { after in
        if let el = after.button.element, CFEqual(el, button) { return true }
        return after.name == card.name && after.excerpt == card.excerpt
    }
}

func resolveToolPressOutcome(
    tool: String,
    pressError: AXError,
    apiDisabled: Bool,
    buttonDismissedAfterPress: Bool
) -> ToolApprovalAttempt {
    if pressError == .success {
        return .allowed(tool)
    }
    if apiDisabled || pressError == .apiDisabled {
        return .pressFailed(tool: tool, error: pressError)
    }
    if mayHavePressedAllow(pressError) && buttonDismissedAfterPress {
        return .allowed(tool)
    }
    return .pressFailed(tool: tool, error: pressError)
}

func allowToolConfirmation(_ axApp: AXUIElement, convId: String, cards: [PendingCard],
                           tools: Set<String>, denyHostPrefixed: Bool,
                           requireHostPrefixed: Bool = false) -> ToolApprovalAttempt {
    // The card or conversation may have changed while the status snapshot was being read.
    var remaining = kMaxAXNodes
    guard let original = approvedCard(cards, tools: tools, denyHostPrefixed: denyHostPrefixed,
                                      requireHostPrefixed: requireHostPrefixed),
          let window = selectedWindow(axApp, convId: convId),
          let current = pendingCards(in: window),
          let card = approvedCard(current, tools: tools, denyHostPrefixed: denyHostPrefixed,
                                  requireHostPrefixed: requireHostPrefixed),
          card.name == original.name, card.excerpt == original.excerpt,
          let button = card.button.element, let previous = original.button.element, CFEqual(button, previous),
          selectedWindow(axApp, convId: convId) != nil,
          axBool(button, kAXEnabledAttribute) == true, confirmationButtonKind(button, remaining: &remaining) == card.button.kind
    else { return .rejected }

    let pressErr = axPress(button)
    if pressErr == .success {
        _ = waitUntil(timeoutSec: 0.9, intervalMs: 50) {
            buttonDismissalState(button) == true
        }
        return .allowed(card.name)
    }
    var dismissedAfterPress = false
    if !axApiDisabled && mayHavePressedAllow(pressErr) {
        dismissedAfterPress = waitUntil(timeoutSec: 0.9, intervalMs: 50) {
            guard let w = selectedWindow(axApp, convId: convId),
                  let afterCards = pendingCards(in: w) else { return false }
            return toolCardDismissed(card, after: afterCards)
        }
    }
    return resolveToolPressOutcome(
        tool: card.name,
        pressError: pressErr,
        apiDisabled: axApiDisabled,
        buttonDismissedAfterPress: dismissedAfterPress
    )
}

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
