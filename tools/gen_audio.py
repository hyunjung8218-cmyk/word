"""index.html의 단어·예문으로 미국/영국 발음 MP3를 생성합니다 (edge-tts 사용).

사용법:  python -m pip install edge-tts
         python tools/gen_audio.py
"""
import asyncio
import re
from pathlib import Path

import edge_tts

ROOT = Path(__file__).resolve().parent.parent
VOICES = {"us": "en-US-JennyNeural", "gb": "en-GB-HollieNeural"}


def slug(word: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", word.lower()).strip("-")


def load_words():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    return re.findall(r'\{w:"([^"]+)".*?e:"([^"]+)"', html)


async def make(text, voice, out, sem):
    if out.exists() and out.stat().st_size > 0:
        return
    async with sem:
        for attempt in range(3):
            try:
                await edge_tts.Communicate(text, voice, rate="-5%").save(str(out))
                return
            except Exception as e:  # 네트워크 오류 시 재시도
                if attempt == 2:
                    print("실패:", out.name, e)
                await asyncio.sleep(1.5)


async def main():
    words = load_words()
    sem = asyncio.Semaphore(6)
    jobs = []
    for acc, voice in VOICES.items():
        d = ROOT / "audio" / acc
        d.mkdir(parents=True, exist_ok=True)
        for w, ex in words:
            jobs.append(make(w, voice, d / f"{slug(w)}.mp3", sem))
            jobs.append(make(ex, voice, d / f"{slug(w)}_ex.mp3", sem))
    await asyncio.gather(*jobs)
    print(f"{len(words)}개 단어, {len(jobs)}개 파일 처리 완료")


if __name__ == "__main__":
    asyncio.run(main())
