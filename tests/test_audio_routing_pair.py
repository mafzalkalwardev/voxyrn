"""Virtual-cable pairing hints for Chrome mic setup."""
from src.audio_routing import paired_capture_hint


def test_cable_input_pairs_to_cable_output():
    assert paired_capture_hint("CABLE In 16 Ch") == "CABLE Output"
    assert paired_capture_hint("CABLE Input") == "CABLE Output"


def test_voicemeeter_speakers_pair_to_out1_not_cable():
    assert paired_capture_hint("Speakers (VB-Audio Voicemeeter VAIO)") == "Voicemeeter Out 1"


def test_point_output_pairs_to_point_input():
    assert paired_capture_hint("Output (VB-Audio Point)") == "Input (VB-Audio Point)"


def test_named_line_and_extra_cable_keep_their_pair():
    assert paired_capture_hint("Line2 Playback") == "Line2 Mic"
    assert paired_capture_hint("CABLE-A Input (VB-Audio Cable A)") == "CABLE-A Output"
