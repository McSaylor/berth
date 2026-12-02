import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Bar popup for save and restore. The button is outside the tiled clients,
// so a save does not record Berth and a restore does not have to place it.
// Every command is an argv to the berth CLI. This file does not launch apps.
Panel {
    id: root

    moduleName: "berth"
    ipcTarget: "berth"

    readonly property string berthBin: "berth"
    property var profiles: []
    property string profileName: ""
    property string banner: ""
    property string job: ""
    property string checkedName: ""
    property string checkLine: ""
    property int checkCode: 1
    property string replacing: ""
    property bool replaceDesk: false
    property string renaming: ""
    property bool renameActive: false
    property string deleting: ""
    property string pendingName: ""
    property string pendingNewName: ""
    property int cursorIndex: -1
    property bool exitSeen: false
    property bool textSeen: false
    property int streamsDone: 0
    property int exitCode: 0
    property string outText: ""
    property string errText: ""

    readonly property bool busy: jobProc.running
    readonly property bool canRestore: panelCanRestore(jobProc.running, checkCode, checkLine) && checkedName !== ""
    readonly property int profileRowHeight: Style.spacing.popupRowHeight + Style.space(10)
    readonly property int maxProfileRows: 6

    implicitWidth: button.implicitWidth
    implicitHeight: button.implicitHeight

    Commons.Translations {
        id: strings
        directory: Qt.resolvedUrl("i18n")
    }

    // @panel-logic-start
    function panelCanRestore(running, code, line) {
        if (running || code !== 0)
            return false
        return line === "Empty. Restore will build it."
            || line === "Partly there. Restore will keep the matches and open the missing windows."
    }

    // An empty workspace, or a desk whose saved workspaces have no windows,
    // uses this sentence. A click restores it. A match, a stranger, and a
    // partly-filled workspace stay on the check result.
    function panelAutoRestore(code, line) {
        return code === 0 && line === "Empty. Restore will build it."
    }

    // The panel shows a check error, a check result, or a restore result.
    // Save and the per-window restore lines stay off this banner.
    function panelMessage(kind, code, out, err) {
        var text = String(out || "").replace(/\s+$/, "")
        var error = String(err || "").replace(/\s+$/, "")
        if (kind === "check") {
            if (code !== 0 && error !== "" && text !== "")
                return error + "\n" + text
            if (code !== 0 && error !== "")
                return error
            return text
        }
        if (kind === "restore")
            return restoreMessage(code, text, error)
        if (code !== 0)
            return error !== "" ? error : text
        return ""
    }

    function restoreMessage(code, text, error) {
        var lines = text === "" ? [] : text.split("\n")
        var kept = []
        for (var i = 0; i < lines.length; i++) {
            var line = lines[i]
            if (line.indexOf("could not place") === 0
                || line.indexOf("cannot properly restore") === 0
                || line === "existing restore already matched"
                || line.indexOf("has nothing to open") !== -1)
                kept.push(line)
        }
        if (code !== 0)
            return kept.length > 0 ? kept.join("\n") : (error !== "" ? error : text)
        if (kept.length === 1)
            return kept[0]
        if (text === "")
            return error
        return "Restored."
    }

    function panelOpenMissing(line) {
        return line === "Partly there. Restore will keep the matches and open the missing windows."
    }

    function saveChoice(desk, field, profiles, replacing) {
        var name = String(field || "").trim()
        if (name === "")
            return { action: "ignore", name: "", desk: !!desk }
        var known = profiles || []
        if (known.indexOf(name) >= 0 && replacing !== name)
            return { action: "prompt", name: name, desk: !!desk }
        return { action: "run", name: name, desk: !!desk }
    }

    function saveArgv(bin, choice) {
        if (!choice || choice.action !== "run" || !choice.name)
            return []
        var argv = [bin, "save", choice.name]
        if (choice.desk)
            argv.push("--desk")
        return argv
    }

    function restoreArgv(bin, name) {
        return [bin, "restore", name]
    }
    // @panel-logic-end

    function refresh() {
        if (jobProc.running)
            return
        profileName = ""
        start("list", [berthBin, "list"])
    }

    function start(kind, argv) {
        if (jobProc.running)
            return false
        job = kind
        exitSeen = false
        textSeen = false
        streamsDone = 0
        exitCode = 0
        outText = ""
        errText = ""
        jobProc.command = argv
        jobProc.running = true
        return true
    }

    function noteStream(which, text) {
        if (which === "out")
            outText = text
        else
            errText = text
        streamsDone += 1
        if (streamsDone >= 2)
            textSeen = true
        maybeFinish()
    }

    function maybeFinish() {
        if (!exitSeen || !textSeen || job === "")
            return
        var kind = job
        var code = exitCode
        var out = outText
        var err = errText
        job = ""
        finish(kind, code, out, err)
    }

    function finish(kind, code, out, err) {
        var text = String(out || "").replace(/\s+$/, "")
        var error = String(err || "").replace(/\s+$/, "")
        if (kind === "list") {
            if (code !== 0) {
                banner = text !== "" ? text : error
                return
            }
            profiles = text === "" ? [] : text.split("\n").filter(function(line) { return line.length > 0 })
            if (cursorIndex >= profiles.length)
                cursorIndex = profiles.length - 1
            return
        }
        var first = text === "" ? "" : text.split("\n")[0]
        if (kind === "check") {
            checkLine = first
            checkCode = code
            if (panelAutoRestore(code, first)) {
                Qt.callLater(root.restore)
                return
            }
        }
        var message = panelMessage(kind, code, text, error)
        if (kind === "check" || kind === "restore" || message !== "") {
            banner = message
            var notice = message === "" ? "" : message.split("\n")[0]
            if (notice !== "" && (kind === "check" || kind === "restore"))
                Quickshell.execDetached(["notify-send", "-a", "Berth", notice])
        } else
            banner = ""
        if (kind === "check")
            return
        checkLine = ""
        checkCode = 1
        if (code === 0 && (kind === "save" || kind === "rename" || kind === "delete")) {
            if (kind === "delete" && checkedName === pendingName)
                checkedName = ""
            if (kind === "rename" && checkedName === pendingName)
                checkedName = pendingNewName
            start("list", [berthBin, "list"])
        }
    }

    function beginRename(name) {
        if (busy || jobProc.running || name === "")
            return
        deleting = ""
        replacing = ""
        renaming = name
    }

    function commitRename(oldName, newName) {
        var next = String(newName || "").trim()
        renaming = ""
        renameActive = false
        if (next === "" || next === oldName)
            return
        pendingName = oldName
        pendingNewName = next
        banner = strings.t("renaming")
        start("rename", [berthBin, "rename", oldName, next])
    }

    function askDelete(name) {
        if (busy || jobProc.running || name === "")
            return
        renaming = ""
        replacing = ""
        deleting = name
        banner = strings.t("delete").arg(name)
    }

    function commitDelete() {
        var name = deleting
        deleting = ""
        if (name === "")
            return
        pendingName = name
        banner = strings.t("deleting")
        start("delete", [berthBin, "delete", name])
    }

    function applyChoice(choice) {
        if (!choice || choice.action === "read-focus")
            return
        if (choice.action === "ignore") {
            nameField.forceActiveFocus()
            return
        }
        if (choice.action === "prompt") {
            replacing = choice.name
            replaceDesk = choice.desk
            banner = strings.t("replace").arg(choice.name)
            return
        }
        var argv = saveArgv(berthBin, choice)
        if (argv.length === 0)
            return
        replacing = ""
        banner = strings.t("saving")
        checkedName = ""
        checkLine = ""
        checkCode = 1
        if (!start("save", argv))
            banner = ""
    }

    function save(field, desk) {
        if (jobProc.running)
            return
        applyChoice(saveChoice(desk, field, profiles, replacing))
    }

    function confirmReplace() {
        if (jobProc.running || replacing === "")
            return
        applyChoice(saveChoice(replaceDesk, replacing, profiles, replacing))
    }

    function activate() {
        if (jobProc.running)
            return
        if (replacing !== "") {
            confirmReplace()
            return
        }
        if (deleting !== "") {
            commitDelete()
            return
        }
        if (renaming !== "" || renameActive)
            return
        if (cursorName() !== "")
            check(cursorName())
    }

    function cancelOrClose() {
        if (replacing !== "" || deleting !== "" || renaming !== "") {
            replacing = ""
            deleting = ""
            renaming = ""
            renameActive = false
            banner = ""
            return
        }
        close()
    }

    function dismissTransient() {
        replacing = ""
        replaceDesk = false
        deleting = ""
        renaming = ""
        renameActive = false
        checkLine = ""
        checkCode = 1
        profileName = ""
        if (job !== "save" && job !== "restore" && job !== "rename" && job !== "delete")
            banner = ""
    }

    function check(name) {
        if (busy || jobProc.running || name === "")
            return
        checkedName = name
        checkLine = ""
        checkCode = 1
        banner = strings.t("checking")
        start("check", [berthBin, "check", name])
    }

    function restore() {
        if (!canRestore)
            return
        var argv = restoreArgv(berthBin, checkedName)
        banner = strings.t("restoring")
        checkLine = ""
        checkCode = 1
        start("restore", argv)
    }

    function moveCursor(delta) {
        if (profiles.length === 0)
            return
        if (cursorIndex < 0)
            cursorIndex = delta > 0 ? 0 : profiles.length - 1
        else
            cursorIndex = Math.min(profiles.length - 1, Math.max(0, cursorIndex + delta))
    }

    function cursorName() {
        if (cursorIndex < 0 || cursorIndex >= profiles.length)
            return ""
        return profiles[cursorIndex]
    }

    Connections {
        target: root
        function onOpenedChanged() {
            if (root.opened)
                root.refresh()
            else
                root.dismissTransient()
        }
    }

    BarIconButton {
        id: button
        anchors.fill: parent
        bar: root.bar
        text: "󰆞"
        onPressed: root.toggle()
    }

    KeyboardPanel {
        id: panel
        anchorItem: button
        owner: root
        bar: root.bar
        open: root.opened
        focusTarget: keyCatcher
        contentWidth: panel.fittedContentWidth(Style.space(340))
        contentHeight: deleting !== ""
            ? panel.fittedContentHeight(deleteColumn.implicitHeight)
            : replacing !== ""
            ? panel.fittedContentHeight(replaceColumn.implicitHeight)
            : panel.fittedContentHeight(mainColumn.implicitHeight)

        PanelKeyCatcher {
            id: keyCatcher
            anchors.fill: parent
            blocked: nameField.activeFocus || root.renameActive
            onCloseRequested: root.cancelOrClose()
            onTabRequested: function(direction) { root.switchPanel(direction) }
            onMoveRequested: function(dx, dy) {
                if (root.replacing !== "" || root.deleting !== "" || root.renaming !== "")
                    return
                if (dy !== 0)
                    root.moveCursor(dy)
            }
            onActivateRequested: root.activate()
        }

        Column {
            id: mainColumn
            anchors.fill: parent
            spacing: Style.spacing.md
            visible: root.replacing === "" && root.deleting === ""

            PanelHero {
                width: parent.width
                title: strings.t("title")
            }

            PanelSectionHeader {
                text: strings.t("profileName")
                foreground: root.bar ? root.bar.foreground : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
            }

            TextField {
                id: nameField
                width: parent.width
                text: root.profileName
                placeholderText: strings.t("needName")
                onTextEdited: root.profileName = text
            }

            Row {
                id: saveRow
                width: parent.width
                spacing: Style.space(6)

                Button {
                    width: (saveRow.width - saveRow.spacing) / 2
                    text: root.job === "save" ? strings.t("saving") : strings.t("saveWorkspace")
                    enabled: !root.busy
                    bordered: true
                    fontSize: Style.font.bodySmall
                    foreground: root.bar ? root.bar.foreground : Color.foreground
                    fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                    horizontalPadding: Style.spacing.controlPaddingX
                    verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                    onClicked: root.save(nameField.text, false)
                }

                Button {
                    width: (saveRow.width - saveRow.spacing) / 2
                    text: root.job === "save" ? strings.t("saving") : strings.t("saveDesk")
                    enabled: !root.busy
                    bordered: true
                    fontSize: Style.font.bodySmall
                    foreground: root.bar ? root.bar.foreground : Color.foreground
                    fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                    horizontalPadding: Style.spacing.controlPaddingX
                    verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                    onClicked: root.save(nameField.text, true)
                }
            }

            PanelSeparator {
                foreground: root.bar ? root.bar.foreground : Color.foreground
            }

            PanelSectionHeader {
                text: strings.tn("profiles", root.profiles.length).arg(Commons.I18n.formatNumber(root.profiles.length))
                foreground: root.bar ? root.bar.foreground : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
            }

            Text {
                width: parent.width
                visible: root.profiles.length === 0
                textFormat: Text.PlainText
                text: strings.t("empty")
                color: Color.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.body
                horizontalAlignment: Text.AlignHCenter
            }

            ListView {
                id: profileList
                width: parent.width
                height: Math.min(contentHeight, root.maxProfileRows * root.profileRowHeight)
                visible: root.profiles.length > 0
                clip: true
                model: root.profiles
                currentIndex: root.cursorIndex
                boundsBehavior: Flickable.StopAtBounds

                delegate: CursorSurface {
                    id: profileRow
                    required property int index
                    required property string modelData
                    width: profileList.width
                    height: root.profileRowHeight
                    hasCursor: root.cursorIndex === index
                    enabled: !root.busy

                    MouseArea {
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: !root.busy && root.renaming !== profileRow.modelData
                        onEntered: root.cursorIndex = profileRow.index
                        onClicked: root.check(profileRow.modelData)
                    }

                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.left: parent.left
                        anchors.leftMargin: Style.spacing.md
                        anchors.right: actions.left
                        anchors.rightMargin: Style.space(4)
                        visible: root.renaming !== profileRow.modelData
                        textFormat: Text.PlainText
                        text: profileRow.modelData
                        color: Color.foreground
                        font.family: Style.font.family
                        font.pixelSize: Style.font.body
                        elide: Text.ElideRight
                    }

                    TextField {
                        id: renameField
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.left: parent.left
                        anchors.leftMargin: Style.spacing.xs
                        anchors.right: actions.left
                        anchors.rightMargin: Style.space(4)
                        visible: root.renaming === profileRow.modelData
                        text: profileRow.modelData
                        onVisibleChanged: {
                            if (!visible)
                                return
                            text = profileRow.modelData
                            forceActiveFocus()
                            selectAll()
                        }
                        onActiveFocusChanged: root.renameActive = activeFocus
                        Keys.onReturnPressed: root.commitRename(profileRow.modelData, text)
                        Keys.onEnterPressed: root.commitRename(profileRow.modelData, text)
                        Keys.onEscapePressed: {
                            root.renaming = ""
                            root.renameActive = false
                        }
                    }

                    Row {
                        id: actions
                        anchors.right: parent.right
                        anchors.rightMargin: Style.spacing.xs
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: Style.space(4)
                        z: 2

                        PanelActionButton {
                            iconText: "󰏫"
                            tooltipText: strings.t("rename")
                            enabled: !root.busy
                            foreground: root.bar ? root.bar.foreground : Color.foreground
                            fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                            onClicked: root.beginRename(profileRow.modelData)
                        }

                        PanelActionButton {
                            iconText: "×"
                            bordered: true
                            tooltipText: strings.t("confirmDelete")
                            enabled: !root.busy
                            foreground: root.bar ? root.bar.foreground : Color.foreground
                            hoverColor: root.bar ? root.bar.urgent : Color.foreground
                            fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                            onClicked: root.askDelete(profileRow.modelData)
                        }
                    }
                }
            }

            PanelSeparator {
                foreground: root.bar ? root.bar.foreground : Color.foreground
            }

            Text {
                width: parent.width
                visible: root.banner !== ""
                textFormat: Text.PlainText
                text: root.banner
                wrapMode: Text.WordWrap
                color: Color.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
            }

            Button {
                width: parent.width
                text: root.job === "restore" ? strings.t("restoring")
                    : root.job === "check" ? strings.t("checking")
                    : root.canRestore && panelOpenMissing(root.checkLine) ? strings.t("openMissing")
                    : strings.t("restore")
                enabled: root.canRestore
                bordered: true
                fontSize: Style.font.bodySmall
                foreground: root.bar ? root.bar.foreground : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                horizontalPadding: Style.spacing.controlPaddingX
                verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                onClicked: root.restore()
            }
        }

        Column {
            id: replaceColumn
            anchors.fill: parent
            spacing: Style.spacing.md
            visible: root.replacing !== ""

            Text {
                width: parent.width
                textFormat: Text.PlainText
                text: root.banner
                wrapMode: Text.WordWrap
                color: Color.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.body
            }

            Button {
                width: parent.width
                text: strings.t("confirmReplace")
                bordered: true
                fontSize: Style.font.bodySmall
                foreground: root.bar ? root.bar.foreground : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                horizontalPadding: Style.spacing.controlPaddingX
                verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                onClicked: root.confirmReplace()
            }

            Button {
                width: parent.width
                text: strings.t("cancel")
                bordered: true
                fontSize: Style.font.bodySmall
                foreground: root.bar ? root.bar.foreground : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                horizontalPadding: Style.spacing.controlPaddingX
                verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                onClicked: root.replacing = ""
            }
        }

        Column {
            id: deleteColumn
            anchors.fill: parent
            spacing: Style.spacing.md
            visible: root.deleting !== ""

            Text {
                width: parent.width
                textFormat: Text.PlainText
                text: root.banner
                wrapMode: Text.WordWrap
                color: Color.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.body
            }

            Button {
                width: parent.width
                text: strings.t("confirmDelete")
                bordered: true
                fontSize: Style.font.bodySmall
                foreground: root.bar ? root.bar.urgent : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                horizontalPadding: Style.spacing.controlPaddingX
                verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                onClicked: root.commitDelete()
            }

            Button {
                width: parent.width
                text: strings.t("cancel")
                bordered: true
                fontSize: Style.font.bodySmall
                foreground: root.bar ? root.bar.foreground : Color.foreground
                fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
                horizontalPadding: Style.spacing.controlPaddingX
                verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
                onClicked: root.deleting = ""
            }
        }
    }

    Process {
        id: jobProc
        stdout: StdioCollector {
            id: jobOut
            waitForEnd: true
            onStreamFinished: root.noteStream("out", text)
        }
        stderr: StdioCollector {
            id: jobErr
            waitForEnd: true
            onStreamFinished: root.noteStream("err", text)
        }
        onExited: function(code) {
            root.exitCode = code
            root.exitSeen = true
            root.maybeFinish()
            finishTimer.restart()
        }
    }

    Timer {
        id: finishTimer
        interval: 200
        repeat: false
        onTriggered: {
            if (!root.exitSeen || root.textSeen || root.job === "")
                return
            root.outText = jobOut.text
            root.errText = jobErr.text
            root.textSeen = true
            root.maybeFinish()
        }
    }
}
