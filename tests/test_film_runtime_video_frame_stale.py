"""Offline runtime must re-seek when the presented frame is stale.

`currentTime` can already be close to the next target while the last RVFC
presented frame still belongs to the previous timeline frame.  The runtime
must not accept that stale presentation or report a mismatch; it has to seek
and confirm a fresh presented frame.
"""
from pathlib import Path


def test_prepare_frame_entry_reseeks_when_presented_media_time_is_stale():
    root = Path(__file__).resolve().parents[1]
    runtime = (root / "webui" / "static" / "js" / "film-runtime.js").read_text(
        encoding="utf-8"
    )
    prepare = runtime[
        runtime.index("async function prepareFrameEntry"):runtime.index(
            "function renderFrame", runtime.index("async function prepareFrameEntry")
        )
    ]
    assert "var presentationTolerance=0.5/Math.max(1,sourceFps)+0.002;" in prepare
    assert "Math.round(desired*sourceFps)" in prepare
    assert "if(Math.abs(snapped-desired)<=0.5/Math.max(1,sourceFps)+0.002)desired=snapped;" in prepare
    assert "await new Promise(function(resolve){setTimeout(resolve,100);});" in prepare
    assert prepare.index("await new Promise(function(resolve){setTimeout(resolve,100);});") > prepare.index("if(!error||!error.filmFrameOvershot)throw error;")
    assert (
        "var lastPresented=Number(entry.lastPresentedMediaTime);" in prepare
    )
    assert (
        "var presentationStale=Number.isFinite(lastPresented)&&"
        "Math.abs(lastPresented-desired)>presentationTolerance;" in prepare
    )
    assert (
        "var needsSeek=Math.abs(finite(el.currentTime,0)-desired)>seekThreshold"
        "||presentationStale;" in prepare
    )
    assert prepare.index("presentationStale") < prepare.index(
        "if(tag==='video'&&needsSeek){"
    )
    assert "if(tag==='video'&&!needsSeek&&!Number.isFinite(entry.lastPresentedMediaTime)){" in prepare

    helper = runtime[
        runtime.index("function waitForPresentedVideoFrame"):runtime.index(
            "function nextFrame()", runtime.index("function waitForPresentedVideoFrame")
        )
    ]
    assert "mediaTime>desired+timeTolerance" in helper
    assert "overshootError.filmFrameOvershot=true;" in helper
    assert "if(!error||!error.filmFrameOvershot)throw error;" in prepare
    assert "for(var retryAttempt=1;retryAttempt<=2&&!presented;retryAttempt++){" in prepare
    assert "frameWait.startPlayback();" in prepare
    assert "if(!retryError||!retryError.filmFrameOvershot||retryAttempt>=2)throw retryError;" in prepare
    assert "maxWaitRate" in helper
    assert "var waitPlaybackRate=Math.min(originalPlaybackRate,waitRateCap);" in helper
    assert (
        "frameWait=waitForPresentedVideoFrame(el,entry,clip,desired,entry.lastPresentedFrames,"
        "entry.lastPresentedMediaTime,frameNumber,t,0.25);" in prepare
    )
