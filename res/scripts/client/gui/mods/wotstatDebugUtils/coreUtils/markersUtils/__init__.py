import json
from functools import partial

import BattleReplay
import BigWorld
import Math
from PlayerEvents import g_playerEvents
from battleground.location_point_manager import COMMAND_NAME_TO_LOCATION_MARKER_SUBTYPE, g_locationPointManager
from chat_commands_consts import BATTLE_CHAT_COMMAND_NAMES as Commands
from chat_commands_consts import _DEFAULT_ACTIVE_COMMAND_TIME, _DEFAULT_SPG_AREA_COMMAND_TIME
from constants import ARENA_GUI_TYPE
from gui.debugUtils import ui
from helpers import dependency
from helpers.CallbackDelayer import CallbackDelayer
from messenger.m_constants import MESSENGER_COMMAND_TYPE
from messenger.proto.events import g_messengerEvents
from messenger_common_chat2 import BATTLE_CHAT_COMMANDS_BY_NAMES
from realm import CURRENT_REALM
from skeletons.gui.battle_session import IBattleSessionProvider

from .MarkerRelay import MarkerRelay
from ...i18n import t

MARKER_COMMANDS = {
  BATTLE_CHAT_COMMANDS_BY_NAMES[name].id: name for name in (
    Commands.ATTENTION_TO_POSITION, Commands.GOING_THERE,
    Commands.SPG_AIM_AREA, Commands.PREBATTLE_WAYPOINT
  )
}
CANCEL_REPLY = BATTLE_CHAT_COMMANDS_BY_NAMES[Commands.CANCEL_REPLY].id
MARKER_NAMES = {COMMAND_NAME_TO_LOCATION_MARKER_SUBTYPE[name]: name for name in MARKER_COMMANDS.values()}


def _trainingPlayer():
  player = BigWorld.player()
  if (not BattleReplay.isPlaying() and getattr(player, 'arenaGuiType', None) == ARENA_GUI_TYPE.TRAINING
      and player.arena and player.arenaUniqueID and player.playerVehicleID):
    return player


def _markerID(sender, waypoint):
  # Reserve two non-replyable (negative) IDs per sender so a ping never replaces a waypoint.
  return -2 * sender - int(waypoint)


def _parseMessage(payload, player):
  if len(payload) > 512:
    return

  try:
    data = json.loads(payload)
  except ValueError:
    return

  if not isinstance(data, dict):
    return

  kind = data.get('type')
  if kind in ('connect', 'disconnect'):
    # Relay presence messages identify a participant by the uuid in its URL.
    uuid = data.get('uuid')
    if not isinstance(uuid, basestring) or not uuid.isdigit():
      return

    try:
      sender = int(uuid)
    except ValueError:
      return

    vehicle = player.arena.vehicles.get(sender)
    if sender == player.playerVehicleID or (vehicle and vehicle['team'] != player.team):
      return kind, sender, None, None
    return

  sender = data.get('vehicleID')
  if type(sender) not in (int, long) or sender <= 0 or sender == player.playerVehicleID:
    return

  vehicle = player.arena.vehicles.get(sender)
  if not vehicle or vehicle['team'] == player.team or vehicle['team'] != data.get('team'):
    return

  if kind == 'removeWaypoint':
    return kind, sender, None, None

  if kind != 'marker':
    return

  name = data.get('command')
  position = data.get('position')
  if name not in MARKER_COMMANDS.values() or not isinstance(position, list) or len(position) != 3:
    return

  if not all(type(v) in (int, long, float) for v in position):
    return

  x, y, z = position
  lower, upper = player.arena.arenaType.boundingBox
  if lower[0] <= x <= upper[0] and lower[1] <= z <= upper[1] and -1000 <= y <= 1000:
    return kind, sender, name, position


class MarkersUtils(CallbackDelayer):
  sessionProvider = dependency.descriptor(IBattleSessionProvider)

  def __init__(self):
    CallbackDelayer.__init__(self)

    self.panel = ui.createPanel(t('section.markersUtils'))
    self.panel.enabled = False
    self.checkbox = self.panel.addCheckboxLine(t('markersUtils.sync'), onToggleCallback=self._onToggle)

    self._relay = None
    self._ownWaypoint = None
    self._connections = {}
    self._outgoing = {}
    self._pending = {}
    self._waypoints = {}
    self._pingTimers = {}

    g_playerEvents.onAvatarReady += self._onAvatarReady
    g_playerEvents.onAvatarBecomeNonPlayer += self._onLeave

  def dispose(self):
    g_playerEvents.onAvatarReady -= self._onAvatarReady
    g_playerEvents.onAvatarBecomeNonPlayer -= self._onLeave
    self.checkbox.onToggle -= self._onToggle

    self._onLeave()

  def _onAvatarReady(self):
    self.panel.enabled = _trainingPlayer() is not None
    self._onToggle(self.checkbox.isChecked)

  def _onLeave(self):
    self.panel.enabled = False
    self._disconnect()

  def _onToggle(self, enabled):
    player = _trainingPlayer()
    if not enabled or not self.panel.enabled or player is None:
      self._disconnect()
      return

    if self._relay is not None:
      return

    channel = '%s-%s-%s-wotstat-debug-utils-markers' % (player.arenaUniqueID, CURRENT_REALM, player.arena.bonusType)
    self._relay = MarkerRelay(player.playerVehicleID, channel, self._onMessage)

    g_messengerEvents.channels.onCommandReceived += self._onCommand

    feedback = self.sessionProvider.shared.feedback
    if feedback:
      feedback.onStaticMarkerAdded += self._onMarkerAdded
      feedback.onStaticMarkerRemoved += self._onWaypointRemoved

    for point in g_locationPointManager.markedAreas.values():
      if point.creatorID == player.playerVehicleID and MARKER_NAMES.get(point.markerSubType) == Commands.GOING_THERE:
        self._onMarkerAdded(point.targetID, point.creatorID, point.position, point.markerSubType)

  def _disconnect(self):
    if self._relay is None:
      return

    g_messengerEvents.channels.onCommandReceived -= self._onCommand

    feedback = self.sessionProvider.shared.feedback
    if feedback:
      feedback.onStaticMarkerAdded -= self._onMarkerAdded
      feedback.onStaticMarkerRemoved -= self._onWaypointRemoved

    self.clearCallbacks()
    self._outgoing.clear()
    self._pending.clear()
    self._connections.clear()

    self._relay.close()
    self._relay = None
    self._ownWaypoint = None

    for sender in list(self._waypoints):
      self._removeWaypoint(sender)

    for sender in list(self._pingTimers):
      self._removePing(sender, cancelTimer=True)

  def _onCommand(self, command):
    if self._relay is None:
      return

    if command.getCommandType() != MESSENGER_COMMAND_TYPE.BATTLE:
      return

    commandID = command.getID()
    name = MARKER_COMMANDS.get(commandID)
    if name is None and commandID != CANCEL_REPLY:
      return

    player = _trainingPlayer()
    if player is None or command.getCommandData()['int64Arg1'] != player.playerVehicleID:
      return

    if commandID == CANCEL_REPLY:
      if command.getRepliedToChatCommand() == Commands.GOING_THERE:
        self._onWaypointRemoved(command.getFirstTargetID())
      return

    self._queueMarker(player, command.getFirstTargetID(), name, command.getMarkedPosition())

  def _onMarkerAdded(self, targetID, creatorID, position, subtype, *args):
    name = MARKER_NAMES.get(subtype)
    player = _trainingPlayer()
    if self._relay and name and player and creatorID == player.playerVehicleID:
      self._queueMarker(player, targetID, name, position)

  def _queueMarker(self, player, targetID, name, pos):
    message = json.dumps({
      'type': 'marker',
      'vehicleID': player.playerVehicleID,
      'team': player.team,
      'command': name,
      'position': [pos.x, pos.y, pos.z]
    })

    if name == Commands.GOING_THERE:
      self._ownWaypoint = (targetID, message)

    # The native marker and chat command can describe the same click in either order.
    self._queueSend(name, message)

  def _queueSend(self, name, message):
    self._outgoing[name] = message

    if not self.hasDelayedCallback(self._flushSend):
      self.delayCallback(0, self._flushSend)

  def _flushSend(self):
    outgoing, self._outgoing = self._outgoing, {}

    if self._relay is None or _trainingPlayer() is None:
      return

    for message in outgoing.itervalues():
      self._relay.send(message)

  def _onWaypointRemoved(self, targetID):
    if self._ownWaypoint is None or self._ownWaypoint[0] != targetID:
      return

    self._ownWaypoint = None

    player = _trainingPlayer()
    if self._relay is None or player is None:
      return

    self._queueSend(Commands.GOING_THERE, json.dumps({
      'type': 'removeWaypoint',
      'vehicleID': player.playerVehicleID,
      'team': player.team
    }))

  def _onMessage(self, payload):
    if self._relay is None:
      return

    player = _trainingPlayer()
    if player is None:
      return

    message = _parseMessage(payload, player)
    if not message:
      return

    kind, sender, name, position = message

    if kind == 'connect':
      # On reconnect we may have missed cancellations. Peers resend their current waypoint.
      if sender == player.playerVehicleID:
        self._connections.clear()

        for vehicleID in list(self._waypoints):
          self._queueDisplay(vehicleID, Commands.GOING_THERE, None)
      else:
        # A new connection can arrive before the previous socket's disconnect.
        self._connections[sender] = self._connections.get(sender, 0) + 1

      if self._ownWaypoint is not None:
        self._queueSend(Commands.GOING_THERE, self._ownWaypoint[1])
      return

    if kind == 'disconnect':
      count = self._connections.pop(sender, 0)
      if count > 1:
        self._connections[sender] = count - 1
        return

    if kind in ('disconnect', 'removeWaypoint'):
      self._queueDisplay(sender, Commands.GOING_THERE, None)
      return

    self._connections.setdefault(sender, 1)
    self._queueDisplay(sender, name, position)

  def _queueDisplay(self, sender, name, position):
    # Only the last update for each slot matters. Never call Scaleform in a socket listener.
    self._pending[sender, name == Commands.GOING_THERE] = (name, position)

    if not self.hasDelayedCallback(self._flushDisplay):
      self.delayCallback(0, self._flushDisplay)

  def _flushDisplay(self):
    pending, self._pending = self._pending, {}

    if self._relay is None or _trainingPlayer() is None:
      return

    for (sender, waypoint), (name, position) in pending.iteritems():
      if position is None:
        self._removeWaypoint(sender)
      else:
        self._displayMarker(sender, name, position, waypoint)

  def _displayMarker(self, sender, name, position, waypoint):
    feedback = self.sessionProvider.shared.feedback
    if not feedback:
      return

    if waypoint and self._waypoints.get(sender) == position:
      return

    # Give Scaleform a frame to release the old clip before reusing its slot.
    if sender in (self._waypoints if waypoint else self._pingTimers):
      if waypoint:
        self._removeWaypoint(sender)
      else:
        self._removePing(sender, cancelTimer=True)

      self._queueDisplay(sender, name, position)
      return

    if waypoint:
      self._waypoints[sender] = position
    else:
      duration = _DEFAULT_SPG_AREA_COMMAND_TIME if name == Commands.SPG_AIM_AREA else _DEFAULT_ACTIVE_COMMAND_TIME
      self._pingTimers[sender] = BigWorld.callback(duration, partial(self._removePing, sender))

    label = self.sessionProvider.getCtx().getPlayerFullName(sender, showVehShortName=False)
    subtype = COMMAND_NAME_TO_LOCATION_MARKER_SUBTYPE[name]
    markerID = _markerID(sender, waypoint)

    feedback.onStaticMarkerAdded(markerID, sender, Math.Vector3(*position), subtype, label, int(waypoint), False)

  def _removeWaypoint(self, sender):
    if self._waypoints.pop(sender, None) is not None:
      self._removeMarker(_markerID(sender, True))

  def _removePing(self, sender, cancelTimer=False):
    if sender not in self._pingTimers:
      return

    timer = self._pingTimers.pop(sender)
    if cancelTimer:
      BigWorld.cancelCallback(timer)

    self._removeMarker(_markerID(sender, False))

  def _removeMarker(self, markerID):
    feedback = self.sessionProvider.shared.feedback
    if feedback:
      feedback.onStaticMarkerRemoved(markerID)
