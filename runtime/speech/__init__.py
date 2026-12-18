"""Speech Recognition Engine — offline ASR + voice activation.

A pluggable recognition provider (Vosk first; interface accommodates
Whisper later) consumes PCM tapped from the Guest Interaction Engine's
single capture process and publishes normalized `speech.*` events.
Armed mode evaluates transcripts against configurable voice activation
rules and requests experiences through the Experience Director.
"""

from .engine import (SPEECH_DEFAULTS, SpeechEngine,
                     validate_speech_config)
from .providers import (SimulatedSpeechProvider,
                        SpeechRecognitionProvider, VoskProvider,
                        discover_models, make_speech_provider,
                        resolve_model_path, vosk_installed)
from .rules import (default_rules, grammar_phrases, match_transcript,
                    normalize_text, validate_rule, validate_rules)

__all__ = ["SPEECH_DEFAULTS", "SpeechEngine", "create_speech_engine",
           "validate_speech_config", "SimulatedSpeechProvider",
           "SpeechRecognitionProvider", "VoskProvider",
           "discover_models", "make_speech_provider",
           "resolve_model_path", "vosk_installed", "default_rules",
           "grammar_phrases", "match_transcript", "normalize_text",
           "validate_rule", "validate_rules"]


def create_speech_engine(cfg=None, rules=None, pcm_source=None,
                         events_log=None, on_director_event=None,
                         playback_active=None, experience_active=None,
                         runtime_state=None, request_activation=None,
                         persist_cb=None, groups_state=None,
                         sequences=None):
    """Runtime wiring entry point."""
    return SpeechEngine(cfg=cfg or {}, rules=rules,
                        pcm_source=pcm_source, events_log=events_log,
                        on_director_event=on_director_event,
                        playback_active=playback_active,
                        experience_active=experience_active,
                        runtime_state=runtime_state,
                        request_activation=request_activation,
                        persist_cb=persist_cb,
                        groups_state=groups_state,
                        sequences=sequences)
