from scripts.scale_report import summarize


def exchange(seconds, start=1.0, verified=True):
    return dict(first_reply_seconds=seconds, verified=verified, prompt_started_at=start,
                capture=[{"droppedBlocks": 0}, {"droppedBlocks": 1}])


def test_scale_summary_requires_verified_replies_under_two_seconds():
    results = [exchange(1.5), exchange(2.0), exchange(1.3, 1.2, False), exchange(None, 1.1, False)]
    report = summarize(results, {"shared_test_agents": True, "speech_exchange_cpu_percent": [60, 80]})
    assert report["verified"] == 2
    assert report["verified_under_2s"] == 1
    assert report["agent_mode"] == "tabs"
    assert report["median_s"] == 1.5
    assert report["p95_s"] == 2.0
    assert report["dropped_blocks"] == 4
    assert report["prompt_spread_s"] == 0.2
    assert report["missing_replies"] == 1
    assert report["mean_host_cpu_percent"] == 70
    assert not report["meets_reply_target"]


def test_scale_summary_handles_unavailable_measurements():
    result = summarize([{"verified": False}], {})
    assert result["median_s"] is None and result["p95_s"] is None
    assert result["dropped_blocks"] is None and result["prompt_spread_s"] is None
    assert result["mean_host_cpu_percent"] is None
    assert not result["meets_reply_target"]


def test_correct_route_can_have_a_mistranscribed_word():
    rows = [dict(exchange(1), input_stt="I have seven apples to disgust."),
            dict(exchange(1), input_stt="I have nine oranges to discuss.")]
    report = summarize(rows, {})
    assert report["verified"] == 2
    assert report["verified_with_full_prompt"] == 1
    assert report["meets_reply_target"]
