import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Segmented tabs: a tinted track with a sliding pill under the current tab.
// Tabs may also carry an optional count pill or render icon-only (narrow).
Rectangle {
  id: root

  property var theme: null
  property var tabs: []            // [{ key, label, count, urgent, icon }]
  property int currentIndex: 0
  property int cursorIndex: -1     // keyboard cursor when the tab row is focused

  signal selected(int index)
  signal hovered(int index)

  readonly property real pad: Style.space(3)
  readonly property real iconTabWidth: Style.spacing.controlHeight + Style.space(6)
  readonly property int iconTabs: {
    var n = 0
    for (var i = 0; i < tabs.length; i++) if (tabs[i].icon) n++
    return n
  }
  readonly property real textTabWidth: (width - 2 * pad - iconTabs * iconTabWidth) / Math.max(1, tabs.length - iconTabs)

  function tabX(index) {
    var x = pad
    for (var i = 0; i < index && i < tabs.length; i++) x += tabs[i].icon ? iconTabWidth : textTabWidth
    return x
  }
  function tabWidth(index) { return index >= 0 && index < tabs.length && tabs[index].icon ? iconTabWidth : textTabWidth }

  implicitHeight: Style.spacing.controlHeight + 2 * pad
  radius: Style.cornerRadius + pad
  color: root.theme ? root.theme.cardFill : Util.alpha(Commons.Color.foreground, 0.04)
  border.width: 1
  border.color: root.theme ? root.theme.hairline : Util.alpha(Commons.Color.foreground, 0.12)

  // Sliding pill.
  Rectangle {
    id: pill
    x: root.tabX(root.currentIndex)
    y: root.pad
    width: root.tabWidth(root.currentIndex)
    height: root.height - 2 * root.pad
    radius: Style.cornerRadius
    color: Util.alpha(Commons.Color.accent, 0.16)
    border.width: 1
    border.color: Util.alpha(Commons.Color.accent, 0.35)

    Behavior on x {
      enabled: !Style.reduceMotion
      NumberAnimation { duration: Style.duration(170); easing.type: Easing.OutCubic }
    }
    Behavior on width {
      enabled: !Style.reduceMotion
      NumberAnimation { duration: Style.duration(170); easing.type: Easing.OutCubic }
    }
  }

  Repeater {
    model: root.tabs
    CursorSurface {
      id: tab
      required property var modelData
      required property int index
      readonly property bool active: root.currentIndex === index
      x: root.tabX(index)
      y: root.pad
      width: root.tabWidth(index)
      height: root.height - 2 * root.pad
      hasCursor: root.cursorIndex === index
      current: false
      bordered: false
      foreground: root.theme ? root.theme.text : Commons.Color.foreground

      Row {
        anchors.centerIn: parent
        spacing: Style.space(6)

        PlainText {
          anchors.verticalCenter: parent.verticalCenter
          text: tab.modelData.icon ? String(tab.modelData.icon) : String(tab.modelData.label || "")
          color: tab.active ? Commons.Color.accent : (tab.hasCursor ? tab.foreground : (root.theme ? root.theme.dim : tab.foreground))
          font.pixelSize: tab.modelData.icon ? Style.font.iconSmall : Style.font.bodySmall
          font.bold: tab.active
        }

        // Count pill: accent for things waiting, danger for failures.
        Rectangle {
          readonly property int count: Number(tab.modelData.count || 0)
          readonly property color tint: tab.modelData.urgent === true ? (root.theme ? root.theme.danger : Commons.Color.urgent) : Commons.Color.accent
          visible: count > 0
          anchors.verticalCenter: parent.verticalCenter
          width: Math.max(height, countText.implicitWidth + Style.space(8))
          height: countText.implicitHeight + Style.space(2)
          radius: height / 2
          color: Util.alpha(tint, tab.active ? 0.3 : 0.2)

          PlainText {
            id: countText
            anchors.centerIn: parent
            text: parent.count > 99 ? "99+" : String(parent.count)
            color: parent.tint
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }
      }

      MouseArea {
        id: tabMouse
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onEntered: root.hovered(tab.index)
        onClicked: root.selected(tab.index)
      }
      PanelToolTip {
        visible: tabMouse.containsMouse && !!tab.modelData.icon
        text: String(tab.modelData.label || "") + " (" + (tab.index + 1) + ")"
      }
    }
  }
}
