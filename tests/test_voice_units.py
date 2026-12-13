from jarvis.voice import phrase_cache
from jarvis.voice.ipc import pack, unpack
from jarvis.voice.session import SentenceSplitter


def test_ipc_roundtrip():
    h, p = unpack(pack({"op": "tts", "text": "héllo"}, b"\x00\x01"))
    assert h == {"op": "tts", "text": "héllo"} and p == b"\x00\x01"


def test_sentence_splitter_streams():
    out = []
    s = SentenceSplitter(out.append)
    for chunk in ["Right away, sir. ", "I've started the ", "build. It should take", " about 3.5 minutes. **Done**"]:
        s.feed(chunk)
    assert out == ["Right away, sir. I've started the build.", "It should take about 3.5 minutes."]
    s.flush()
    assert out[-1] == "Done"


def test_phrase_cache_roundtrip(config):
    sig = phrase_cache.voice_signature(config)
    text = phrase_cache.render("Task complete, {title}.", config)
    assert text == "Task complete, sir."
    assert phrase_cache.lookup(text, sig) is None
    pcm = b"\x10\x00" * 2400
    phrase_cache.write_wav(phrase_cache.path_for(text, sig), pcm)
    assert phrase_cache.read_pcm(phrase_cache.lookup(text, sig)) == pcm
    assert (text, str(phrase_cache.path_for(text, sig))) not in phrase_cache.missing_phrases(config)
    config.set("voice.kokoro_voice", "bm_lewis")  # new voice -> new cache key
    assert phrase_cache.lookup(text, phrase_cache.voice_signature(config)) is None
