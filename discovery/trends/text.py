from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from discovery.trends.config import TrendConfig

# Common function words for several frequent YouTube languages. Lists are
# intentionally compact and configurable via TrendConfig.extra_stopwords.
_STOPWORDS = frozenset(
    """
    a an the and or but if then else of in on at to for from with by as is are was were be been being
    this that these those it its they them their we our you your i me my he she his her him who whom
    what when where why how which not no yes so than too very can could should would will just about
    into over after before more most all any some only also up out off again vs via per each other such
    do does did done have has had having there here one two get got make made
    и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было
    вот от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас
    опять уж вам ведь там потом себя ничего ей может они тут где есть надо ней для мы тебя их чем была
    сам чтоб без будто чего раз тоже себе под будет тогда кто этот того потому этого какой совсем ним
    здесь этом один почти мой тем чтобы нее сейчас были куда зачем всех никогда можно при наконец два об
    другой хоть после над больше тот через эти нас про всего них какая много разве три эту моя свою этой
    перед иногда лучше чуть том нельзя такой им более всегда конечно всю между это
    el la los las un una unos unas y o pero si de del al en con por para que se su sus lo como más
    es son fue ser está están este esta estos estas
    der die das den dem des ein eine einen einem einer und oder aber wenn dann als von vom zu zum zur
    im in am auf aus mit bei nach über unter ist sind war waren wird werden nicht kein keine
    le la les un une des et ou mais si de du au aux en dans sur avec pour par que qui ce cette ces
    est sont était être pas ne
    o a os as um uma uns umas e ou mas se de do da dos das em no na nos nas por para que quem com
    sem é são foi ser está estão este esta estes estas
    il lo la i gli le un uno una di del della dei degli delle e o ma se che chi con per tra fra
    è sono era essere non
    """.split()
)

# Format/platform technical noise. These words are removed before any thematic
# matching so generic words such as "video" or "shorts" cannot form groups.
_TECH_NOISE = frozenset(
    """
    youtube youtuber video videos shorts short shortvideo reel reels viral trending trend official
    hd fullhd uhd 4k 8k 1080p 720p 60fps 30fps full fullvideo clip clips live stream streaming
    subscribe subscribed like share comment comments notification notifications premiere trailer
    teaser mp4 hdr new best top status whatsapp
    """.split()
)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


@dataclass(frozen=True, slots=True)
class TitleFeatures:
    normalized_title: str
    tokens: tuple[str, ...]
    unigrams: frozenset[str]
    phrases: frozenset[str]


def _stopwords_for(config: TrendConfig) -> frozenset[str]:
    extra = {
        token
        for word in config.extra_stopwords
        if isinstance(word, str)
        for token in _TOKEN_RE.findall(unicodedata.normalize("NFKC", word).casefold())
    }
    return _STOPWORDS | _TECH_NOISE | extra


def _normalize_raw(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(normalized.split())


def _raw_token_stream(text: str) -> list[str]:
    """Tokenize normalized text, adding character bigrams for CJK runs."""

    result: list[str] = []
    for raw in _TOKEN_RE.findall(_normalize_raw(text)):
        if _CJK_RE.search(raw):
            if len(raw) >= 2:
                result.extend(raw[index:index + 2] for index in range(len(raw) - 1))
            elif raw:
                result.append(raw)
        else:
            result.append(raw)
    return result


def extract_title_features(title: str | None, config: TrendConfig) -> TitleFeatures:
    """Normalize a title, remove stopwords/noise and extract keywords/phrases."""

    if not isinstance(title, str) or not title.strip():
        return TitleFeatures("", (), frozenset(), frozenset())
    stopwords = _stopwords_for(config)
    normalized = _normalize_raw(title)
    tokens: list[str] = []
    for token in _raw_token_stream(normalized):
        if token in stopwords:
            continue
        is_cjk = bool(_CJK_RE.search(token))
        if not is_cjk and len(token) < config.min_token_length:
            continue
        if token.isdigit():
            continue
        tokens.append(token)
    phrases = frozenset(
        f"{first} {second}" for first, second in zip(tokens, tokens[1:])
    )
    return TitleFeatures(
        normalized_title=normalized,
        tokens=tuple(tokens),
        unigrams=frozenset(tokens),
        phrases=phrases,
    )


def normalize_tag(tag: object, config: TrendConfig) -> str | None:
    """Normalize one tag to canonical words; drop noise-only tags."""

    if not isinstance(tag, str) or not tag.strip():
        return None
    stopwords = _stopwords_for(config)
    normalized = _normalize_raw(tag.lstrip("#"))
    words: list[str] = []
    for token in _raw_token_stream(normalized):
        if token in stopwords or token.isdigit():
            continue
        if not _CJK_RE.search(token) and len(token) < config.min_token_length:
            continue
        words.append(token)
    if not words:
        return None
    return " ".join(words)


def normalize_tags(tags: object, config: TrendConfig) -> frozenset[str]:
    if not isinstance(tags, (list, tuple, set, frozenset)):
        return frozenset()
    normalized = {normalize_tag(tag, config) for tag in tags}
    return frozenset(tag for tag in normalized if tag)


def normalize_language(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("_", "-")
    return normalized or None


def effective_language(
    default_language: str | None, default_audio_language: str | None
) -> str | None:
    return normalize_language(default_language) or normalize_language(default_audio_language)
