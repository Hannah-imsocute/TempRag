DEFAULT_CATEGORY = "미분류"
MAX_CATEGORY_LENGTH = 100

PRESET_CATEGORIES: tuple[str, ...] = (
    "교무처",
    "국제교류원(한국어교육센터)",
    "기획처(대학규정, 혁신, AID)",
    "대학인권센터",
    "마음건강상담센터",
    "산학처(부트캠프, 신산업앵커)",
    "생활관",
    "장애학생지원센터",
    "평생교육원",
    "학생취업처",
    "학술정보원",
)


# 카테고리 이름을 공백 정리 후 기본값 또는 검증된 문자열로 반환합니다.
def normalize_category(value: str | None) -> str:
    if not value:
        return DEFAULT_CATEGORY
    cleaned = " ".join(value.replace("\x00", "").split())
    if not cleaned:
        return DEFAULT_CATEGORY
    if len(cleaned) > MAX_CATEGORY_LENGTH:
        raise ValueError(f"카테고리 이름은 {MAX_CATEGORY_LENGTH}자 이하여야 합니다.")
    return cleaned
