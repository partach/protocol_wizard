# custom_components/protocol_wizard/protocols/mqtt/client.py
"""MQTT protocol client implementation - Event-Driven Architecture."""
from __future__ import annotations

import asyncio
import logging
import json
import threading
import time
import uuid
from typing import Any

import paho.mqtt.client as mqtt_client

from ..base import BaseProtocolClient

_LOGGER = logging.getLogger(__name__)


def _topic_matches(subscription: str, topic: str) -> bool:
    """True if an MQTT subscription (with + / # wildcards) covers a topic."""
    sub_levels = subscription.split("/")
    topic_levels = topic.split("/")
    for index, level in enumerate(sub_levels):
        if level == "#":
            return True  # this level and everything below it
        if index >= len(topic_levels):
            return False
        if level not in ("+", topic_levels[index]):
            return False
    return len(sub_levels) == len(topic_levels)


class MQTTClient(BaseProtocolClient):
    """MQTT client with event-driven pub/sub architecture."""

    def __init__(
        self,
        broker: str,
        port: int = 1883,
        username: str | None = None,
        password: str | None = None,
        client_id: str | None = None,
        timeout: float = 10.0,
        tls: bool = False,
    ):
        """Initialize MQTT client."""
        self.broker = broker
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout
        self.tls = tls

        self._client: mqtt_client.Client | None = None
        self._connected = False
        
        # Message cache: topic -> {payload, qos, retain, timestamp}
        self._message_cache: dict[str, dict] = {}
        
        # Track subscribed topics (persistent subscriptions): topic -> qos
        self._subscribed_topics: dict[str, int] = {}

        # Topics subscribed only for a one-off read (card/service): topic -> time
        self._temporary_topics: dict[str, float] = {}

        self._lock = asyncio.Lock()

        # The cache and the subscription tables are written from paho's network
        # thread and read from the event loop.
        self._state_lock = threading.Lock()
        # Connection bookkeeping
        self._loop_started = False
        self._tls_configured = False
        self._connect_error: str | None = None
        self._reported_error: str | None = None
        
        # Generate client ID (unique per client; a broker drops the older of
        # two connections that use the same ID)
        if client_id:
            self._client_id = client_id
        else:
            self._client_id = f"protocol_wizard_{uuid.uuid4().hex[:12]}"

    def _on_connect(self, client, userdata, flags, reason_code=0, properties=None):
        """Callback when connected to broker (runs in paho's thread)."""
        failed = getattr(reason_code, "is_failure", None)
        if failed is None:
            failed = reason_code != 0

        if not failed:
            _LOGGER.info("MQTT connected to %s:%s", self.broker, self.port)
            self._connected = True
            self._connect_error = None
            self._reported_error = None
            
            # Resubscribe to all topics on reconnect
            with self._state_lock:
                subscriptions = list(self._subscribed_topics.items())
            for topic, qos in subscriptions:
                try:
                    self._client.subscribe(topic, qos=qos)
                except Exception as err:
                    _LOGGER.error("Failed to resubscribe to %s: %s", topic, err)
        else:
            # The broker refused us (wrong credentials, not authorised, ...)
            self._connected = False
            self._connect_error = str(reason_code)

    def _report_failure(self, message: str) -> None:
        """Log a connection problem once, not on every retry."""
        if message != self._reported_error:
            self._reported_error = message
            _LOGGER.error("%s", message)
        else:
            _LOGGER.debug("%s", message)

    def _stop_loop(self) -> None:
        """Stop paho's background thread and close the socket (blocking)."""
        if self._client is None:
            return
        try:
            self._client.disconnect()
        except Exception:
            pass
        if self._loop_started:
            self._client.loop_stop()
            self._loop_started = False

    def _on_disconnect(self, client, userdata, *args):
        """Callback when disconnected from broker (runs in paho's thread)."""
        _LOGGER.debug("MQTT disconnected from %s:%s (%s)", self.broker, self.port, args)
        self._connected = False

    def _on_message(self, client, userdata, msg):
        """
        Callback when message received (event-driven!).
        This runs continuously in background, caching ALL messages.
        NOTE: This runs in paho-mqtt's thread, not asyncio!
        """
        topic = msg.topic
        
        try:
            # Try to decode as JSON
            payload = msg.payload.decode('utf-8')
            try:
                payload_data = json.loads(payload)
            except json.JSONDecodeError:
                # Not JSON, keep as string
                payload_data = payload
        except UnicodeDecodeError:
            # Binary data
            payload_data = msg.payload.hex()
        
        # Cache the message (this is the key!)
        with self._state_lock:
            self._message_cache[topic] = {
                "payload": payload_data,
                "qos": msg.qos,
                "retain": msg.retain,
                "timestamp": time.time(),  # Use time.time() not asyncio
            }
        
   #     _LOGGER.debug("Cached message for topic %s: %s", topic, payload_data)

    async def connect(self) -> bool:
        """Establish connection to MQTT broker and start background loop."""
        try:
            if self._client is None:
                self._client = mqtt_client.Client(
                    client_id=self._client_id,
                    callback_api_version=mqtt_client.CallbackAPIVersion.VERSION2
                )
                
                if self.username:
                    self._client.username_pw_set(self.username, self.password or None)
                
                self._client.on_connect = self._on_connect
                self._client.on_disconnect = self._on_disconnect
                self._client.on_message = self._on_message

            # Connect in thread-safe way
            needs_tls = self.tls and not self._tls_configured
            self._connect_error = None

            def do_connect():
                if needs_tls:
                    # Verifies the broker certificate against the system CA store.
                    # Loads certificates from disk, so it runs in the executor.
                    self._client.tls_set()
                    self._tls_configured = True
                # Start from a clean state when this is a retry
                self._stop_loop()
                self._client.connect(self.broker, self.port, keepalive=60)
                self._client.loop_start()  # Start background message receiver
                self._loop_started = True

            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, do_connect)

            # Wait for the broker to accept (or refuse) the connection
            for _ in range(int(self.timeout * 10)):
                if self._connected:
                    return True
                if self._connect_error:
                    break
                await asyncio.sleep(0.1)

            # Do not leave paho retrying in the background (with a wrong
            # password it would hammer the broker); the next poll tries again.
            await loop.run_in_executor(None, self._stop_loop)
            if self._connect_error:
                self._report_failure(
                    f"MQTT broker {self.broker}:{self.port} refused the connection: {self._connect_error}"
                )
            else:
                self._report_failure(f"MQTT connection timeout to {self.broker}:{self.port}")
            return False

        except Exception as err:
            self._report_failure(f"MQTT connection to {self.broker}:{self.port} failed: {err}")
            self._connected = False
            return False

    async def disconnect(self) -> None:
        """Close connection and stop background loop."""
        if self._client:
            try:
                await asyncio.get_running_loop().run_in_executor(None, self._stop_loop)
                _LOGGER.info("MQTT disconnected and loop stopped")
            except Exception as err:
                _LOGGER.error("Error during MQTT disconnect: %s", err)
            
            self._connected = False

    async def subscribe_persistent(self, topic: str, qos: int = 0, temporary: bool = False) -> bool:
        """
        Subscribe to topic persistently (event-driven).
        Messages are automatically cached by _on_message callback.
        
        Args:
            topic: MQTT topic (can use wildcards: + or #)
            qos: Quality of Service
            temporary: subscribed for a one-off read; removed again later by
                prune_temporary() unless an entity starts using the topic
            
        Returns:
            True if subscribed successfully
        """
        if not self._connected:
            _LOGGER.warning("Cannot subscribe - not connected")
            return False
        
        try:
            qos = max(0, min(2, int(qos)))
        except (TypeError, ValueError):
            qos = 0

        # Already subscribed (with at least this QoS)?
        with self._state_lock:
            current_qos = self._subscribed_topics.get(topic)
            if not temporary:
                # An entity now uses this topic: keep the subscription
                self._temporary_topics.pop(topic, None)
        if current_qos is not None and current_qos >= qos:
            return True
        
        try:
            def do_subscribe():
                result = self._client.subscribe(topic, qos=qos)
                return result[0] == mqtt_client.MQTT_ERR_SUCCESS
            
            success = await asyncio.get_event_loop().run_in_executor(None, do_subscribe)
            
            if success:
                with self._state_lock:
                    self._subscribed_topics[topic] = qos
                    if temporary and current_qos is None:
                        self._temporary_topics[topic] = time.time()
                return True
            else:
                _LOGGER.error("Failed to subscribe to %s", topic)
                return False
                
        except Exception as err:
            _LOGGER.error("MQTT subscribe error: %s", err)
            return False

    async def unsubscribe(self, topic: str) -> None:
        """Unsubscribe from a topic and drop cached messages nothing else covers."""
        with self._state_lock:
            was_subscribed = self._subscribed_topics.pop(topic, None) is not None
            self._temporary_topics.pop(topic, None)
            remaining = list(self._subscribed_topics)
            for cached_topic in list(self._message_cache):
                if not any(_topic_matches(sub, cached_topic) for sub in remaining):
                    del self._message_cache[cached_topic]

        if not was_subscribed or not self._client or not self._connected:
            return

        try:
            await asyncio.get_event_loop().run_in_executor(
                None, self._client.unsubscribe, topic
            )
        except Exception as err:
            _LOGGER.debug("MQTT unsubscribe from %s failed: %s", topic, err)

    async def prune_temporary(self, keep: set[str] | None = None, max_age: float = 300.0) -> None:
        """Drop subscriptions made for one-off reads once they are old enough."""
        keep = keep or set()
        now = time.time()
        with self._state_lock:
            expired = [
                topic for topic, since in self._temporary_topics.items()
                if topic not in keep and now - since >= max_age
            ]
        for topic in expired:
            await self.unsubscribe(topic)

    def get_cached_message(self, topic: str) -> Any | None:
        """
        Get cached message for topic (instant!).
        Supports wildcards: + (single level) and # (multi-level)
        
        Args:
            topic: MQTT topic (can include wildcards)
            
        Returns:
            Cached payload or None if no message received yet
            If wildcard used, returns dict of {topic: payload}
        """
        # Check if topic contains wildcards
        if '+' in topic or '#' in topic:
            import re
            # First, escape all regex special characters EXCEPT + and #
            # Then convert MQTT wildcards to regex patterns
            pattern = re.escape(topic)  # Escape everything first
            pattern = pattern.replace(r'\+', '[^/]+')  # + = single level (no slashes)
            pattern = pattern.replace(r'\#', '.*')     # # = multi-level (anything)
            pattern = f"^{pattern}$"
            
     #       _LOGGER.debug("Wildcard pattern: %s → regex: %s", topic, pattern)
            
            regex = re.compile(pattern)
            
            # Find all matching topics (snapshot: paho's thread adds to the cache)
            with self._state_lock:
                cached_items = list(self._message_cache.items())
            matches = {}
            for cached_topic, cached_data in cached_items:
                if regex.match(cached_topic):
                    matches[cached_topic] = cached_data["payload"]
            
    #        _LOGGER.debug("Wildcard %s matched %d topics", topic, len(matches))
            return matches if matches else None
        else:
            # Exact topic match
            with self._state_lock:
                cached = self._message_cache.get(topic)
            if cached:
                return cached["payload"]
            return None

    async def read(self, address: str, **kwargs) -> Any | None:
        """
        Read from MQTT topic (for card/services).
        For one-time reads, subscribe temporarily and wait for message.
        Supports wildcards: + (single level) and # (multi-level)
        
        Args:
            address: MQTT topic (can include wildcards)
            wait_time: How long to wait for message
            
        Returns:
            Payload, dict of {topic: payload} for wildcards, or None
        """
        topic = address
        wait_time = kwargs.get("wait_time", 5.0)
        is_wildcard = '+' in topic or '#' in topic
        
        # Check if already cached (from persistent subscription)
        cached = self.get_cached_message(topic)
        if cached is not None:
            if is_wildcard:
     #           _LOGGER.debug("Returning %d cached topics matching %s", len(cached), topic)
              pass
            else:
      #          _LOGGER.debug("Returning cached value for %s", topic)
              pass
            return cached
        
        # Not cached - subscribe and wait for message
        if is_wildcard:
#            _LOGGER.debug("Subscribing to wildcard %s and waiting %.1fs", topic, wait_time)
            pass
        else:
 #           _LOGGER.debug("No cache for %s, subscribing and waiting %.1fs", topic, wait_time)
            pass
        # Subscribe (will start caching messages). Subscriptions made here are
        # temporary unless an entity uses the topic - see prune_temporary().
        success = await self.subscribe_persistent(topic, temporary=True)
        if not success:
            _LOGGER.error("Failed to subscribe to %s", topic)
            return None
        
        # IMPORTANT: Give broker time to send retained messages!
        # Wildcards may match MANY topics (e.g., $SYS/# = 100+ topics)
        # so we need to wait longer for all retained messages to arrive
        if is_wildcard:
            # Poll cache while waiting - messages arrive over ~1-2 seconds
            poll_deadline = asyncio.get_event_loop().time() + 2.0
            last_count = 0
            stable_checks = 0
            
            while asyncio.get_event_loop().time() < poll_deadline:
                await asyncio.sleep(0.2)  # Check every 200ms
                cached = self.get_cached_message(topic)
                
                if cached:
                    current_count = len(cached)
                    if current_count > last_count:
                        # Still receiving messages
         #               _LOGGER.debug("Wildcard %s: %d topics received", topic, current_count)
                        last_count = current_count
                        stable_checks = 0
                    else:
                        # Count stable - might be done
                        stable_checks += 1
                        if stable_checks >= 3:  # Stable for 600ms
          #                  _LOGGER.debug("Wildcard %s: stabilized at %d topics", topic, current_count)
                            break
            
      #      _LOGGER.info("Wildcard %s: received %d total topics", topic, last_count)
        else:
            await asyncio.sleep(0.5)  # 500ms for single topics
        
        # Check cache immediately after subscribe (retained messages should be here)
        cached = self.get_cached_message(topic)
        if cached is not None:
            if is_wildcard:
       #         _LOGGER.info("Got %d retained topics matching %s after subscribe", len(cached), topic)
                pass
            else:
       #         _LOGGER.info("Got retained message for %s immediately after subscribe", topic)
                pass
            return cached
        
        # No retained message - wait for live message
        if is_wildcard:
   #         _LOGGER.debug("No retained messages for %s, waiting for live messages", topic)
            pass
        else:
    #        _LOGGER.debug("No retained message for %s, waiting for live message", topic)
            pass
        deadline = asyncio.get_event_loop().time() + wait_time
        while asyncio.get_event_loop().time() < deadline:
            cached = self.get_cached_message(topic)
            if cached is not None:
                if is_wildcard:
   #                 _LOGGER.info("Got %d live topics matching %s", len(cached), topic)
                    pass
                else:
    #                _LOGGER.info("Got live message for %s", topic)
                    pass
                return cached
            await asyncio.sleep(0.1)
        
        _LOGGER.warning("No message received matching %s after %.1fs", topic, wait_time)
        return None

    async def write(self, address: str, value: Any, **kwargs) -> bool:
        """
        Publish message to MQTT topic.
        
        Args:
            address: MQTT topic to publish to
            value: Message payload (will be JSON-encoded if dict/list)
            qos: Quality of Service (0, 1, or 2)
            retain: Whether to retain message
        
        Returns:
            True if successful
        """
        if not self._connected:
            raise ConnectionError("MQTT client not connected")
        
        topic = address
        try:
            qos = max(0, min(2, int(kwargs.get("qos") or 0)))
        except (TypeError, ValueError):
            qos = 0
        retain = bool(kwargs.get("retain", False))
        
        # Convert value to string/bytes
        if isinstance(value, (dict, list)):
            payload = json.dumps(value)
        elif isinstance(value, bytes):
            payload = value
        else:
            payload = str(value)
        
        try:
            def do_publish():
                result = self._client.publish(topic, payload, qos=qos, retain=retain)
                # For QoS > 0, wait for publish to complete (with timeout)
                if qos > 0:
                    result.wait_for_publish(timeout=5.0)
                return result.rc == mqtt_client.MQTT_ERR_SUCCESS
            
            # Run in executor with timeout wrapper
            try:
                success = await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(None, do_publish),
                    timeout=10.0  # 10 second timeout for publish
                )
            except asyncio.TimeoutError:
                _LOGGER.error("MQTT publish timeout for topic %s", topic)
                return False
            
            if success:
       #         _LOGGER.debug("Published to %s: %s (qos=%d, retain=%s)", topic, payload, qos, retain)
                pass
            else:
                _LOGGER.error("Failed to publish to %s", topic)
            
            return success
            
        except Exception as err:
            _LOGGER.error("MQTT publish error: %s", err)
            return False

    @property
    def is_connected(self) -> bool:
        """Connection status."""
        return self._connected
    
    def get_subscription_count(self) -> int:
        """Get number of active subscriptions."""
        return len(self._subscribed_topics)
    
    def get_cache_size(self) -> int:
        """Get number of cached messages."""
        return len(self._message_cache)
