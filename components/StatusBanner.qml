import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// One-line status card used where a list is empty: a tinted glyph badge,
// a bold title and a short detail. Replaces tall centered empty states.
Rectangle {
  id: root

  property var theme: null
  property string glyph: ""
  property color tone: Commons.Color.accent
  property string title: ""
  property string detail: ""

  implicitHeight: Math.max(badge.height, texts.implicitHeight) + Style.space(16)
  radius: Style.cornerRadius
  color: Util.alpha(tone, 0.08)
  border.width: 1
  border.color: Util.alpha(tone, 0.22)

  Rectangle {
    id: badge
    anchors.left: parent.left
    anchors.leftMargin: Style.space(10)
    anchors.verticalCenter: parent.verticalCenter
    width: Style.space(30)
    height: width
    radius: width / 2
    color: Util.alpha(root.tone, 0.16)

    PlainText {
      anchors.centerIn: parent
      text: root.glyph
      color: root.tone
      font.pixelSize: Style.font.icon
    }
  }

  ColumnLayout {
    id: texts
    anchors.left: badge.right
    anchors.leftMargin: Style.space(10)
    anchors.right: parent.right
    anchors.rightMargin: Style.space(12)
    anchors.verticalCenter: parent.verticalCenter
    spacing: Style.space(1)

    PlainText {
      Layout.fillWidth: true
      text: root.title
      color: root.theme ? root.theme.text : Commons.Color.foreground
      font.pixelSize: Style.font.body
      font.bold: true
    }
    PlainText {
      Layout.fillWidth: true
      visible: text !== ""
      text: root.detail
      color: root.theme ? root.theme.dim : Commons.Color.foreground
      font.pixelSize: Style.font.caption
    }
  }
}
