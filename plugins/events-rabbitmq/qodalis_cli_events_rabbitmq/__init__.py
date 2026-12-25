"""Qodalis CLI events-rabbitmq plugin: the server's events over RabbitMQ."""

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "🐇"

from .codec import SIGNATURE_HEADER, binding_key, decode_event, encode_event, routing_key, sign, valid_signature
from .plugin import events_exchange
from .transport import RETRY_SUFFIXES, RabbitEventTransport

__all__ = ["RETRY_SUFFIXES", "RabbitEventTransport", "SIGNATURE_HEADER", "binding_key", "decode_event", "encode_event", "events_exchange", "routing_key", "sign", "valid_signature"]
