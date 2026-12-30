import Cocoa
import ApplicationServices
import Foundation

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

func buttonChildLabels(_ el: AXUIElement, remaining: inout Int) -> [ButtonText]? {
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

func mayHavePressedAllow(_ error: AXError) -> Bool {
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
