import XCTest

final class HubNativeUITests: XCTestCase {
    private var app: XCUIApplication!
    override func setUpWithError() throws {
        continueAfterFailure = false
        app = XCUIApplication()
        app.launchEnvironment["HUB_TESTING"] = "1"
        app.launchEnvironment["HUB_UI_TESTING"] = "1"
        app.launchEnvironment["HUB_INPUT_DIAGNOSTICS"] = "0"
        app.launchEnvironment["HUB_RESET_FIXTURE"] = "1"
        XCUIDevice.shared.orientation = .portrait
        app.launch()
        XCTAssertTrue(app.tabBars.buttons["项目"].waitForExistence(timeout: 12))
        waitForStablePortrait()
    }
    override func tearDownWithError() throws {
        if app.state == .runningForeground { XCUIDevice.shared.orientation = .portrait; waitForStablePortrait() }
        app.terminate()
    }
    private func capture(_ name: String) { let attachment = XCTAttachment(screenshot: XCUIScreen.main.screenshot()); attachment.name = name; attachment.lifetime = .keepAlways; add(attachment) }
    private func waitForStablePortrait(keyboard: Bool = false) {
        let deadline = Date().addingTimeInterval(12)
        var previous: [CGRect] = []
        var stableSince: Date?
        while Date() < deadline {
            let window = app.windows.firstMatch.frame
            var frames = [window]
            var ready = window.height > window.width && window.width > 0
            if keyboard {
                let keys = app.keyboards.firstMatch.frame
                let composer = app.textFields["chat.composer"].frame
                frames += [keys, composer]
                ready = ready && keys.height > 0 && window.contains(composer) && composer.maxY <= keys.minY + 1
            }
            if ready && frames == previous {
                if let since = stableSince, Date().timeIntervalSince(since) >= 1 { return }
                if stableSince == nil { stableSince = Date() }
            } else { stableSince = nil }
            previous = frames
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
        }
        capture("portrait-layout-not-stable")
        XCTFail("Portrait layout did not settle: \(previous)")
    }
    private func typeDraft(_ text: String, evidence: String) {
        let composer = app.textFields["chat.composer"]
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        composer.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["chat.dismiss-keyboard"].waitForExistence(timeout: 5))
        waitForStablePortrait(keyboard: true)
        composer.typeText(text)
        let completeValue = XCTNSPredicateExpectation(predicate: NSPredicate(format: "value == %@", text), object: composer)
        let result = XCTWaiter.wait(for: [completeValue], timeout: 15)
        capture(evidence)
        XCTAssertEqual(result, .completed, "Native keyboard input must reach the editor before testing persistence. Current value: \(composer.value ?? "")")
    }
    private func waitForStableLandscape() {
        let deadline = Date().addingTimeInterval(12)
        var previous: [CGRect] = []
        var stableSince: Date?
        while Date() < deadline {
            let window = app.windows.firstMatch.frame
            let keyboard = app.keyboards.firstMatch.frame
            let composer = app.textFields["chat.composer"].frame
            let send = app.buttons["发送消息"].frame
            let frames = [window, keyboard, composer, send]
            let landscape = window.width > window.height && keyboard.width > keyboard.height
            let contained = window.contains(composer) && window.contains(send)
            let aboveKeyboard = composer.maxY <= keyboard.minY + 1 && send.maxY <= keyboard.minY + 1
            if landscape && contained && aboveKeyboard && frames == previous {
                if let since = stableSince, Date().timeIntervalSince(since) >= 1 { return }
                if stableSince == nil { stableSince = Date() }
            } else { stableSince = nil }
            previous = frames
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
        }
        capture("landscape-layout-not-stable")
        XCTFail("Landscape window, keyboard, composer and send frames did not settle: \(previous)")
    }

    func testNativeTabsDetailsAndLocalBackWithoutWebView() {
        XCTAssertEqual(app.webViews.count, 0)
        XCTAssertTrue(app.textFields["instant.composer"].waitForExistence(timeout: 5))
        capture("native-chat-portrait")
        app.tabBars.buttons["项目"].tap()
        capture("native-project-list")
        app.buttons["project.workspace-team"].tap()
        XCTAssertTrue(app.textFields["chat.composer"].waitForExistence(timeout: 4))
        app.tabBars.buttons["智能体"].tap()
        capture("native-agent-list")
        app.buttons["agent.1"].tap()
        XCTAssertTrue(app.staticTexts["职责"].waitForExistence(timeout: 4))
        capture("native-agent-detail")
        app.navigationBars.buttons.firstMatch.tap()
        XCTAssertTrue(app.buttons["agent.1"].exists)
        app.tabBars.buttons["工作"].tap()
        app.buttons["task.3"].tap()
        XCTAssertTrue(app.navigationBars["工作详情"].waitForExistence(timeout: 4))
        capture("native-task-detail")
        app.navigationBars.buttons.firstMatch.tap()
        app.tabBars.buttons["工具箱"].tap()
        capture("native-toolbox-list")
        app.buttons["tool.devices"].tap()
        XCTAssertTrue(app.staticTexts["执行连接尚未就绪"].waitForExistence(timeout: 5))
        capture("native-offline-devices")
        app.navigationBars.buttons.firstMatch.tap()
        app.buttons["tool.feedback"].tap()
        XCTAssertTrue(app.textFields["简要说明"].waitForExistence(timeout: 4))
        XCTAssertEqual(app.webViews.count, 0)
    }
    func testOfflineDraftSurvivesTabsRelaunchAndLandscape() {
        app.buttons["项目对话"].tap()
        typeDraft("Offline draft 42", evidence: "offline-draft-before-changing-tabs")
        // Use the visible native control, never tap a tab through the keyboard.
        XCTAssertTrue(app.scrollViews["chat.messages"].exists)
        let dismiss = app.buttons["chat.dismiss-keyboard"]
        let banner = XCUIApplication(bundleIdentifier: "com.apple.springboard")
            .descendants(matching: .any).matching(identifier: "NotificationShortLookView").firstMatch
        if banner.exists { XCTAssertTrue(banner.waitForNonExistence(timeout: 15)) }
        XCTAssertTrue(dismiss.waitForExistence(timeout: 5))
        XCTAssertTrue(dismiss.isHittable)
        dismiss.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 5))
        XCTAssertTrue(app.tabBars.buttons["工具箱"].isHittable)
        app.tabBars.buttons["工具箱"].tap()
        XCTAssertTrue(app.buttons["tool.library"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.tabBars.buttons["项目"].isHittable)
        app.tabBars.buttons["项目"].tap()
        XCTAssertEqual(app.textFields["chat.composer"].value as? String, "Offline draft 42")
        capture("native-offline-draft-portrait")
        app.textFields["chat.composer"].tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        capture("native-portrait-keyboard")
        XCUIDevice.shared.orientation = .landscapeLeft
        XCTAssertTrue(app.textFields["chat.composer"].waitForExistence(timeout: 5))
        waitForStableLandscape()
        XCTAssertTrue(app.keyboards.firstMatch.exists)
        XCTAssertTrue(app.textFields["chat.composer"].isHittable)
        XCTAssertTrue(app.buttons["发送消息"].isHittable)
        XCTAssertTrue(app.buttons["添加图片或视频"].isHittable)
        XCTAssertTrue(app.buttons["添加文件"].isHittable)
        XCTAssertTrue(app.staticTexts["离线 · 可继续查看和写草稿"].isHittable)
        XCTAssertFalse(app.staticTexts["Siri, Dictation & Privacy"].exists)
        capture("native-offline-draft-landscape")
        app.terminate()
        app.launchEnvironment["HUB_RESET_FIXTURE"] = "0"
        app.launch()
        app.buttons["项目对话"].tap()
        XCTAssertTrue(app.textFields["chat.composer"].waitForExistence(timeout: 8))
        XCTAssertEqual(app.textFields["chat.composer"].value as? String, "Offline draft 42")
        XCTAssertTrue(app.staticTexts["离线 · 可继续查看和写草稿"].exists)
        XCTAssertEqual(app.webViews.count, 0)
    }
    func testInstantReconnectsWithoutLeavingTheComposer() {
        app.terminate()
        app.launchEnvironment["HUB_TEST_INSTANT_RECOVERY"] = "1"
        app.launch()
        let input = app.textFields["instant.composer"]
        XCTAssertTrue(input.waitForExistence(timeout: 10))
        input.tap()
        input.typeText("Keep my draft")
        let model = app.buttons["instant.model"]
        let connected = NSPredicate(format: "label CONTAINS %@", "已重新连接")
        expectation(for: connected, evaluatedWith: model)
        waitForExpectations(timeout: 15)
        XCTAssertEqual(input.value as? String, "Keep my draft")
    }
    func testRoomChangePreservesSeparateDrafts() {
        app.buttons["项目对话"].tap()
        typeDraft("Existing room draft", evidence: "existing-room-input-before-navigation")
        app.buttons["切换对话"].tap()
        app.buttons["发起新对话"].tap()
        typeDraft("New room draft", evidence: "new-room-input-before-navigation")
        app.buttons["切换对话"].tap()
        app.buttons["room.1"].tap()
        XCTAssertEqual(app.textFields["chat.composer"].value as? String, "Existing room draft")
        app.buttons["切换对话"].tap(); app.buttons["发起新对话"].tap()
        XCTAssertEqual(app.textFields["chat.composer"].value as? String, "New room draft")
        capture("native-new-room-draft")
    }
    func testInstantDraftIsIndependentAndColdLaunchStartsInInstantChat() {
        let instant = app.textFields["instant.composer"]
        XCTAssertTrue(instant.waitForExistence(timeout: 8))
        instant.tap()
        instant.typeText("Instant draft")
        app.buttons["收起键盘"].tap()
        app.buttons["项目对话"].tap()
        XCTAssertTrue(app.textFields["chat.composer"].waitForExistence(timeout: 5))
        XCTAssertNotEqual(app.textFields["chat.composer"].value as? String, "Instant draft")
        app.terminate()
        app.launchEnvironment["HUB_RESET_FIXTURE"] = "0"
        app.launch()
        XCTAssertTrue(instant.waitForExistence(timeout: 8))
        XCTAssertEqual(instant.value as? String, "Instant draft")
    }
    func testLandscapeAttachmentsPendingAndStatusRemainAccessible() {
        app.terminate()
        app.launchEnvironment["HUB_COMPOSER_DETAILS_FIXTURE"] = "1"
        app.launch()
        app.buttons["项目对话"].tap()
        XCTAssertTrue(app.textFields["chat.composer"].waitForExistence(timeout: 8))
        XCUIDevice.shared.orientation = .landscapeLeft
        let landscape = XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in
            let frame = self.app.windows.firstMatch.frame
            return frame.width > frame.height
        }, object: nil)
        XCTAssertEqual(XCTWaiter.wait(for: [landscape], timeout: 8), .completed)
        app.textFields["chat.composer"].tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        waitForStableLandscape()
        XCTAssertEqual(app.textFields["chat.composer"].value as? String, "Attachment and pending draft")
        XCTAssertTrue(app.textFields["chat.composer"].isEnabled)
        XCTAssertTrue(app.buttons["chat.composer-details"].isHittable)
        XCTAssertTrue(app.buttons["添加图片或视频"].isHittable)
        XCTAssertTrue(app.buttons["添加文件"].isHittable)
        XCTAssertTrue(app.buttons["发送消息"].isHittable)
        XCTAssertFalse(app.buttons["发送消息"].isEnabled)
        XCTAssertTrue(app.staticTexts["离线 · 可继续查看和写草稿"].isHittable)
        capture("native-landscape-attachments-pending-keyboard")
        app.buttons["chat.composer-details"].tap()
        XCTAssertTrue(app.navigationBars["本条消息"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["上一条消息待确认"].exists)
        XCTAssertTrue(app.buttons["查收"].exists)
        XCTAssertTrue(app.buttons["重试"].exists)
        let remove = app.buttons["移除 参考说明.txt"]
        capture("native-landscape-composer-details")
        app.scrollViews["chat.composer-details-content"].swipeUp()
        let visibleFile = XCTNSPredicateExpectation(predicate: NSPredicate { _, _ in
            let window = self.app.windows.firstMatch.frame
            return remove.isHittable && window.contains(remove.frame) && remove.frame.maxY < window.maxY - 20
        }, object: nil)
        XCTAssertEqual(XCTWaiter.wait(for: [visibleFile], timeout: 5), .completed)
        capture("native-landscape-composer-files-scrolled")
        remove.tap()
        XCTAssertFalse(remove.exists)
        app.navigationBars["本条消息"].buttons["完成"].tap()
        XCTAssertEqual(app.textFields["chat.composer"].value as? String, "Attachment and pending draft")
    }
}
