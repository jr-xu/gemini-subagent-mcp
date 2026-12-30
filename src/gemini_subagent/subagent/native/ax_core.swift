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
    var continued: Bool?
    var stopped: Bool?
    var is_selected: Bool?
    var pending_tool_confirmation: String?
    var dump: [String]?
    var tool_allowed: String?
    var ambiguous: Bool? = nil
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
            guard key.count > kConnectedFoldersPlistKeySuffix.count,
                  key.hasSuffix(kConnectedFoldersPlistKeySuffix),
                  let bms = dict[key] as? [String: Data] else { continue }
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
    let insertAuthorized: (String) -> Void = { rawPath in
        guard isUnaliasedExistingDirectory(rawPath) else { return }
        let p = canonicalPath(rawPath)
        if isAllowedMountRoot(p) {
            paths.insert(p)
        }
    }

    for bms in connectedFolderBookmarkDicts(in: dict, account: account) {
        for (_, data) in bms {
            // 优先通过 resourceValues 读取书签路径，避免在 macOS 27.3 下每次调用
            // URL(resolvingBookmarkData:) 消费 Gemini.app 应用沙盒扩展向 stderr 打印 sandbox_extension_consume failed: 22。
            if let vals = URL.resourceValues(forKeys: [.pathKey], fromBookmarkData: data),
               let rawPath = vals.path, !rawPath.isEmpty {
                insertAuthorized(rawPath)
                continue
            }
            var isStale = false
            if let url = try? URL(
                resolvingBookmarkData: data,
                options: [.withoutUI, .withoutMounting],
                relativeTo: nil,
                bookmarkDataIsStale: &isStale
            ), !isStale {
                insertAuthorized(url.path)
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
var lastAxReadFailureDetail: String? = nil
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

func axCopyAttributeRaw(_ el: AXUIElement, _ name: String) -> (error: AXError, value: AnyObject?) {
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

func axSearch(_ el: AXUIElement, maxDepth: Int,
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
func searchOutsideOutline(_ root: AXUIElement, maxDepth: Int,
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

func axPerformAction(_ el: AXUIElement, _ action: String) -> AXError {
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

func axSetValue(_ el: AXUIElement, _ value: CFTypeRef) -> AXError {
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

func findInContent(_ mw: AXUIElement, windowDepth: Int = 18,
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

private func isPreferredComposerTextArea(_ el: AXUIElement, desc: String) -> Bool {
    let normDesc = desc.replacingOccurrences(of: "’", with: "'").lowercased()
    return desc.contains("分配任务") || desc.contains("接下来做什么") || desc.contains("问问") ||
           normDesc.contains("assign") || normDesc.contains("ask") || normDesc.contains("what's next") ||
           axString(el, kAXHelpAttribute).contains("Gemini")
}

private func isTaskModeComposerDescription(_ desc: String) -> Bool {
    let lower = desc.lowercased()
    return desc.contains("分配任务") || lower.contains("assign") || lower.contains("task")
}

private func isFolderButton(_ desc: String, id: String) -> Bool {
    return (desc == "文件夹" || desc == "Folders" || desc == "Folder") &&
        !id.hasPrefix("sidebar.conversation.")
}

private func isRemoveFolderButton(_ desc: String, help: String) -> Bool {
    return help == "移除此选择" || help == "Remove this selection" || (desc == "移除" && help.contains("选择"))
}

func findComposerTextArea(_ mw: AXUIElement) -> AXUIElement? {
    let matchPreferred: (AXUIElement, String) -> Bool = { el, role in
        guard role == "AXTextArea" else { return false }
        return isPreferredComposerTextArea(el, desc: axString(el, kAXDescriptionAttribute))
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
        return isFolderButton(axString(el, kAXDescriptionAttribute), id: axString(el, kAXIdentifierAttribute))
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
        isRemoveFolderButton(axString(el, kAXDescriptionAttribute), help: axString(el, kAXHelpAttribute))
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
    return withAXFailureTracking {
        let failures = axReadFailures
        let (root, maxDepth) = contentScope(mw, windowDepth: 20)
        guard !axApiDisabled, failures == axReadFailures else { return false }
        // Preserve windowDepth: 20 for composer lookup vs windowDepth: 15 for the 3 control checks.
        let controlDepth = maxDepth - 5

        func scan(_ scanRoot: AXUIElement, depthLimit: Int, checkControls: Bool) -> (
            matched: Bool,
            sawComposer: Bool,
            truncated: Bool
        ) {
            var matched = false
            var sawTaskModeButton = false
            var sawPreferredComposer = false
            var sawComposer = false
            let truncated = walkAX(scanRoot, maxDepth: depthLimit) { node, depth in
                let role = axString(node, kAXRoleAttribute)
                guard !axApiDisabled, failures == axReadFailures else { return .stop }
                if role == "AXOutline" { return .skipChildren }
                if checkControls && depth <= controlDepth {
                    if role == "AXButton" {
                        let desc = axString(node, kAXDescriptionAttribute)
                        let id = axString(node, kAXIdentifierAttribute)
                        guard !axApiDisabled, failures == axReadFailures else { return .stop }
                        if isFolderButton(desc, id: id) {
                            matched = true
                            return .stop
                        }
                        let help = axString(node, kAXHelpAttribute)
                        guard !axApiDisabled, failures == axReadFailures else { return .stop }
                        if isRemoveFolderButton(desc, help: help) {
                            matched = true
                            return .stop
                        }
                        if !sawTaskModeButton && id == "chat-input-mode-assign" {
                            sawTaskModeButton = true
                            if help.contains("切换到对话") || help.lowercased().contains("switch to chat") {
                                matched = true
                                return .stop
                            }
                        }
                    } else if !sawTaskModeButton, axString(node, kAXIdentifierAttribute) == "chat-input-mode-assign" {
                        sawTaskModeButton = true
                        let help = axString(node, kAXHelpAttribute)
                        guard !axApiDisabled, failures == axReadFailures else { return .stop }
                        if help.contains("切换到对话") || help.lowercased().contains("switch to chat") {
                            matched = true
                            return .stop
                        }
                    }
                }
                if role == "AXTextArea", !sawPreferredComposer {
                    sawComposer = true
                    let desc = axString(node, kAXDescriptionAttribute)
                    let preferred = isPreferredComposerTextArea(node, desc: desc)
                    guard !axApiDisabled, failures == axReadFailures else { return .stop }
                    if preferred {
                        sawPreferredComposer = true
                        if isTaskModeComposerDescription(desc) {
                            matched = true
                            return .stop
                        }
                    }
                }
                return .descend
            }
            return truncated ? (false, false, true) : (matched, sawComposer, false)
        }

        let primary = scan(root, depthLimit: maxDepth, checkControls: true)
        if primary.truncated { return false }
        if primary.matched { return true }
        if !primary.sawComposer && root !== mw {
            let fallback = scan(mw, depthLimit: 20, checkControls: false)
            return !fallback.truncated && fallback.matched
        }
        return false
    }
}
