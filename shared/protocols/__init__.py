"""Provider protocol definitions for future AI services.

These abstract interfaces define the extension points for planned
integrations (ElevenLabs, LLM APIs, cloud speech recognition, Sync Labs,
D-ID, HeyGen LiveAvatar, Home Assistant, MQTT, local GPU rendering).

v0.1.0 ships no concrete implementations — they exist so characters and
the runtime can be coded against stable contracts without depending on any
single external provider.
"""

from abc import ABC, abstractmethod


class SpeechRecognitionProvider(ABC):
    """Converts captured guest audio into text."""

    @abstractmethod
    def transcribe(self, audio_path: str, language: str = "en") -> dict:
        """Return {"text": str, "confidence": float, ...}."""


class ConversationalProvider(ABC):
    """Generates a character response from conversation context."""

    @abstractmethod
    def respond(self, prompt: str, character: dict, history: list) -> dict:
        """Return {"text": str, "usage": {...}}."""


class TextToSpeechProvider(ABC):
    """Synthesizes speech audio for a character voice."""

    @abstractmethod
    def synthesize(self, text: str, voice_id: str, out_path: str) -> dict:
        """Write audio to out_path; return {"duration_sec": float, ...}."""


class LipSyncProvider(ABC):
    """Produces lip-synchronized video from a source clip + speech audio."""

    @abstractmethod
    def render(self, source_video: str, audio_path: str, out_path: str) -> dict:
        """Return {"duration_sec": float, "job_id": str|None}."""


class RenderingProvider(ABC):
    """Produces character imagery/animation (procedural or cloud)."""

    @abstractmethod
    def render_frame(self, character: dict, params: dict, out_path: str) -> dict:
        """Return render metadata."""


class ExternalCapabilityProvider(ABC):
    """Bridges to external systems (Home Assistant, MQTT, ...)."""

    @abstractmethod
    def execute(self, capability: str, params: dict) -> dict:
        """Return {"result": ...} or raise ProviderError."""


class ProviderError(Exception):
    """Raised by provider implementations for recoverable failures."""
