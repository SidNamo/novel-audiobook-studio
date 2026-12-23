"""Is a registry name a proper name or only a description? (TASK-078)

`provisional` (임시 엔티티) means *a person or group the text refers to only by a description* – "사내", "검은 옷의
남자", "경비병들", "리외의 아내", "늙은 스페인 환자". A character the text names ("장 타루", "그랑", "코타르",
"메르시에 과장", "미셸 씨") is not provisional, even when the model sends provisional=true (the first S2 of the
user's book marked 14 named characters as provisional).

The decision is deterministic and conservative (three answers):

* ``named``       – at least one token is a proper name: a word that is not a known description word, modifier,
                    possessive, number or nationality ("타루", "그랑", "메르시에" + title "과장", "미셸" + "씨"), or a
                    Korean full name (surname + 1–2 syllables);
* ``descriptive`` – every token is a description word: person/role/kin nouns (사내·환자·수위·아내·경비병),
                    a plural of one (경비병들), a possessive ("리외의", "옷의" – the entity is described *relative to*
                    someone, so "리외의 아내" stays descriptive although 리외 is a name), a modifier before the head
                    noun (늙은·검은·이름 없는), a number (백여·두) or a nationality (스페인);
* ``uncertain``   – no proper-name token, but a word that might be a common noun the lists do not know (a 2–3
                    syllable word ending in a person-noun suffix such as -자/-인/-원/-수: "포위자", "점원") → the
                    model's flag is kept.

Names written in another script than the source language (a Latin "Unnamed patient" in a Korean book) are relabelled
in the source language: a Korean alias the entity already has, else a word-by-word Korean label for a description
made of known English words ("이름 없는 환자"), else a short Korean quote from the text about the entity, else
"이름 없는 인물". The original spelling is kept as an alias. A Latin spelling the source text itself contains
("alien이 차갑게 말했다") is the source spelling and is kept.
"""
from __future__ import annotations

import re

NAMED, DESCRIPTIVE, UNCERTAIN = "named", "descriptive", "uncertain"

# person / role / kinship / collective nouns that only describe somebody (Korean)
_KO_NOUNS = set("""
사내 남자 여자 남성 여성 남 녀 명 노인 노파 늙은이 젊은이 할아버지 할머니 아이 어린이 아기 꼬마 소년 소녀 청년 처녀 아가씨
아저씨 아주머니 아줌마 부인 신사 숙녀 사람 인물 자 놈 녀석 분 이 인형 존재 그림자 목소리 누군가 누구 모두 일동 일행 무리 군중
패거리 환자 수위 문지기 경비 경비병 경비원 보초 병사 군인 장교 하사 졸병 경찰 경관 순경 형사 헌병 판사 검사 변호사 기자 의사
간호사 간호원 신부 수녀 목사 사제 수도사 스님 선사 도사 상인 점원 종업원 웨이터 손님 주인 하인 하녀 시녀 머슴 노예 운전사 운전수
노동자 인부 선원 어부 농부 사냥꾼 승객 이웃 친구 동료 아내 남편 어머니 아버지 엄마 아빠 아들 딸 형 형님 누나 누님 오빠 언니
동생 삼촌 이모 고모 숙모 외삼촌 조카 손자 손녀 부하 상관 대장 두목 수령 관리 공무원 직원 과장 부장 국장 서장 시장 지사 교수 박사
선생 선생님 학생 거지 노숙자 장님 맹인 낯선이 이방인 외국인 시민 주민 마을사람 마을 사람들 부부 가족 일가 행인 구경꾼 관객 청중
포로 죄수 범인 살인자 피해자 증인 사자 전령 비서 집사 요리사 마부 의원 회원 대표 위원 장군 대령 대위 중위 소위 소령 상사 병장
""".split())
# a title or honorific: after a proper name it marks a named person ("메르시에 과장", "미셸 씨"); alone it describes
_KO_TITLES = set("""씨 님 군 양 옹 공 경 과장 부장 국장 서장 시장 지사 교수 박사 선생 선생님 신부 목사 의사 판사 검사 형사 경감 경위
대령 대위 중위 소령 장군 부인 영감 사장 회장 원장 소장 대장 노인 할멈 영감님 여사""".split())
_KO_MODIFIERS = set("""그 이 저 한 두 세 네 다섯 어느 다른 어떤 첫 첫째 둘째 셋째 또 또다른 웬 이름 없는 이름모를 모르는 낯선 늙은 젊은
어린 키 큰 작은 마른 뚱뚱한 여윈 수상한 이상한 창백한 검은 흰 붉은 푸른 늙수그레한 나이든 나이 든 살찐 맹목의 같은 많은 여러
몇 몇몇 모든 각 각각""".split())
_KO_NATIONS = set("""스페인 프랑스 영국 독일 이탈리아 미국 러시아 중국 일본 한국 조선 아랍 알제리 모로코 오랑 파리 유럽 아프리카 아시아
스위스 벨기에 네덜란드 포르투갈 그리스 터키 폴란드 체코 오스트리아 헝가리 북쪽 남쪽 동쪽 서쪽 시골 도시""".split())
_KO_PERSON_SUFFIX = ("쟁이", "장이", "꾼", "자", "인", "원", "수", "사", "생", "병", "관", "부", "객", "녀", "공", "상", "족")
_NUM = re.compile(r"^[0-9０-９일이삼사오육칠팔구십백천만몇수여]+(?:여|명|여명|인|여인)?$")
_HANGUL = re.compile(r"[가-힣]")
_LATIN = re.compile(r"[A-Za-z]")

_EN_DESC = {
    "unnamed": "이름 없는", "nameless": "이름 없는", "unknown": "정체 모를", "mysterious": "수수께끼의", "old": "늙은",
    "elderly": "늙은", "aged": "늙은", "young": "젊은", "little": "어린", "small": "작은", "tall": "키 큰", "fat": "뚱뚱한",
    "thin": "마른", "strange": "낯선", "another": "다른", "other": "다른", "first": "첫째", "second": "둘째",
    "man": "남자", "men": "남자들", "woman": "여자", "women": "여자들", "boy": "소년", "girl": "소녀", "child": "아이",
    "children": "아이들", "kid": "아이", "person": "사람", "people": "사람들", "stranger": "낯선 사람", "crowd": "군중",
    "patient": "환자", "patients": "환자들", "guard": "경비병", "guards": "경비병들", "soldier": "병사", "soldiers": "병사들",
    "doctor": "의사", "nurse": "간호사", "priest": "신부", "official": "관리", "officer": "경관", "policeman": "경찰",
    "police": "경찰", "clerk": "직원", "waiter": "웨이터", "servant": "하인", "maid": "하녀", "wife": "아내",
    "husband": "남편", "mother": "어머니", "father": "아버지", "son": "아들", "daughter": "딸", "neighbor": "이웃",
    "neighbour": "이웃", "voice": "목소리", "concierge": "수위", "doorman": "수위", "janitor": "수위", "porter": "수위",
    "spanish": "스페인", "french": "프랑스", "arab": "아랍", "german": "독일", "english": "영국", "customer": "손님",
    "passenger": "승객", "worker": "노동자", "workers": "노동자들", "group": "무리", "citizen": "시민", "citizens": "시민들",
    "journalist": "기자", "reporter": "기자", "judge": "판사", "prisoner": "죄수", "sick": "아픈", "dying": "죽어가는",
}
_EN_DROP = {"the", "a", "an", "of", "some", "one"}


def _strip_plural(tok: str) -> str:
    return tok[:-1] if tok.endswith("들") and len(tok) > 1 else tok


def _ko_token(tok: str, last: bool, prev_is_name: bool) -> str:
    """'desc' | 'title' | 'name' | 'unsure' for one Korean token."""
    base = _strip_plural(tok)
    if base in _KO_TITLES and (prev_is_name or not last):
        return "title"
    if base in _KO_NOUNS or base in _KO_TITLES or tok in _KO_MODIFIERS or base in _KO_NATIONS:
        return "desc"
    if _NUM.match(tok):
        return "desc"
    if tok.endswith("의") and len(tok) >= 2:       # possessive: "리외의 아내", "검은 옷의 남자", "백여 명의"
        return "desc"
    if not last and (tok.endswith(("은", "는", "던", "운", "린", "른")) or (tok.endswith("한") and len(tok) >= 3)):
        return "desc"                                   # modifier before the head noun: 늙은, 이름 없는, 수상한
    if not last and len(tok) >= 2 and tok.endswith(("을", "를", "에서", "와", "과")):  # not 에/로: 메르시에, 카를로
        return "desc"                                   # inside a descriptive phrase: "혈의를 입은 인형", "칼을 든 자"
    if base.endswith("인") and base[:-1] in _KO_NATIONS:  # 스페인인, 아랍인
        return "desc"
    if len(base) <= 3 and base.endswith(_KO_PERSON_SUFFIX):
        return "unsure"                                 # 포위자, 점원, 김철수 – a common noun or a name? (model decides)
    return "name"


def classify(name: str, language: str | None = None) -> tuple[str, str]:
    """(named | descriptive | uncertain, short reason) for an entity label."""
    s = re.sub(r"[\"'“”‘’()（）\[\]「」『』]", " ", name or "").strip()
    s = re.sub(r"\s*[–—-]\s*장면\s*\d+$", "", s)  # "이름 없는 인물 – 장면 3"
    if not s:
        return UNCERTAIN, "empty"
    if _HANGUL.search(s):
        toks = [t for t in re.split(r"[\s·,]+", s) if t]
        kinds: list[str] = []
        for i, t in enumerate(toks):
            kinds.append(_ko_token(t, i == len(toks) - 1, bool(kinds) and kinds[-1] == "name"))
        if "name" in kinds:
            names = [t for t, k in zip(toks, kinds) if k == "name"]
            return NAMED, "고유 이름: " + " ".join(names) + (" + 호칭" if "title" in kinds else "")
        if "unsure" in kinds:
            return UNCERTAIN, "판단 불가 단어: " + " ".join(t for t, k in zip(toks, kinds) if k == "unsure")
        return DESCRIPTIVE, "묘사만: " + " ".join(toks)
    if _LATIN.search(s):
        words = [w for w in re.split(r"[\s,]+", s) if w]
        low = [w.lower().strip(".'’") for w in words]
        if any(w in _EN_DESC or w in _EN_DROP for w in low) or any(w[:1].islower() for w in words):
            caps = [w for w, l in zip(words, low) if w[:1].isupper() and l not in _EN_DESC and l not in _EN_DROP]
            if caps and not any(l in ("unnamed", "nameless", "unknown") for l in low):
                return NAMED, "고유 이름: " + " ".join(caps)
            return DESCRIPTIVE, "묘사만(영어): " + s
        return NAMED, "고유 이름(로마자): " + s
    return UNCERTAIN, "규칙 없음(문자 체계)"


def decide_provisional(name: str, model_flag: bool, language: str | None = None) -> tuple[bool, str | None]:
    """The flag to store and, when it differs from the model's, why."""
    verdict, why = classify(name, language)
    if verdict == NAMED and model_flag:
        return False, f"이름 있는 인물을 임시로 보냄 → 임시 해제 ({why})"
    if verdict == DESCRIPTIVE and not model_flag:
        return True, f"묘사로만 부르는 인물 → 임시 ({why})"
    return model_flag, None


def _script_mismatch(name: str, language: str | None) -> bool:
    lang = (language or "").lower().split("-")[0]
    return lang in ("ko",) and bool(_LATIN.search(name or "")) and not _HANGUL.search(name or "")


def source_language_label(name: str, language: str | None, aliases: list[str] | None = None,
                          quotes: list[str] | None = None, in_text=None) -> str | None:
    """A source-language label for a name written in another script, or None when the name is fine (or nothing
    better than the original is known – a Latin proper name without a Korean alias stays as it is). `in_text(name)`
    → True when the source text itself writes that spelling ("alien이 말했다"): then it IS the source spelling."""
    if not _script_mismatch(name, language):
        return None
    if in_text is not None and in_text(name):
        return None
    for a in aliases or []:
        if _HANGUL.search(a or "") and not _LATIN.search(a or ""):
            return a.strip()[:100]
    verdict, _ = classify(name, language)
    if verdict == NAMED:
        return None
    words = [w.lower().strip(".'’") for w in re.split(r"[\s,]+", name) if w]
    words = [w for w in words if w not in _EN_DROP]
    if words and all(w in _EN_DESC for w in words):
        return " ".join(_EN_DESC[w] for w in words)[:100]
    for q in quotes or []:
        q = (q or "").strip()
        if _HANGUL.search(q) and len(q) <= 20:
            return q
    return "이름 없는 인물"


def normalize_new(nc: dict, language: str | None, in_text=None) -> tuple[dict, list[str]]:
    """Apply both rules to a model-proposed entity (before it is matched against the registry)."""
    notes = []
    nc = dict(nc)
    label = source_language_label(nc["name"], language, nc.get("aliases"), [nc.get("gender_quote") or ""], in_text)
    if label and label != nc["name"]:
        notes.append(f"원문 언어와 다른 이름 '{nc['name']}' → '{label}'")
        nc["aliases"] = list(dict.fromkeys([*(nc.get("aliases") or []), nc["name"]]))
        nc["aliases"] = [a for a in nc["aliases"] if a != label]
        nc["name"] = label
    flag, why = decide_provisional(nc["name"], bool(nc.get("provisional")), language)
    if why:
        notes.append(why)
    nc["provisional"] = flag
    return nc, notes
