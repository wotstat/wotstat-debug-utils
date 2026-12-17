from itertools import cycle

import websocket
from helpers.CallbackDelayer import CallbackDelayer

from ...Logger import Logger

RELAY_URLS = (
  'wss://widgets-relay.wotstat.info/',
  'wss://ru.widgets-relay.wotstat.info/',
  'wss://widgets-relay.mtstat.info/',
)
CONNECT_TIMEOUT = 5
RETRY_DELAY = 1
PING_INTERVAL = 5
PONG_TIMEOUT = 5


class MarkerRelay(CallbackDelayer):

  def __init__(self, vehicleID, channel, onMessage):
    CallbackDelayer.__init__(self)
    self._query = '?uuid=%s&channel=%s' % (vehicleID, channel)
    self._onMessage = onMessage
    self._urls = cycle(RELAY_URLS)
    self._client = None
    self._connect()

  def close(self):
    self.clearCallbacks()
    if self._client is not None:
      client, self._client = self._client, None
      # terminate also detaches listeners, including onClosed.
      client.terminate()

  def _connect(self):
    self._url = next(self._urls)
    try:
      self._client = websocket.Client()
      listener = self._client.listener
      listener.onOpened += self._onOpened
      listener.onFailed += self._onDisconnected
      listener.onClosed += self._onDisconnected
      listener.onMessage += self._onFrame
      self.delayCallback(CONNECT_TIMEOUT, self._retry, 'connection timeout')
      if not self._client.open(self._url + self._query, reconnect=False):
        self._retry('open failed')
    except Exception as error:
      self._retry(error)

  def _retry(self, reason):
    if self.hasDelayedCallback(self._connect):
      return
    Logger.instance().warn('Marker relay %s unavailable (%s), trying next address' % (self._url, reason))
    self.close()
    self.delayCallback(RETRY_DELAY, self._connect)

  def _onDisconnected(self, server, code, reason):
    # Never destroy the native client from inside its own listener.
    self.delayCallback(0, self._retry, '%s: %s' % (code, reason))

  def _onOpened(self, server):
    self.stopCallback(self._retry)
    self.delayCallback(PING_INTERVAL, self._ping)

  def _ping(self):
    self.delayCallback(PONG_TIMEOUT, self._retry, 'pong timeout')
    self.send('ping')

  def _onFrame(self, code, payload):
    if code != websocket.OpCode.Text:
      return
    if payload == 'pong':
      self.stopCallback(self._retry)
      self.delayCallback(PING_INTERVAL, self._ping)
    else:
      self._onMessage(payload)

  def send(self, message):
    if self._client is None or self._client.status != websocket.ConnectionStatus.Opened:
      return
    try:
      self._client.sendText(message)
    except Exception as error:
      self._retry(error)
