"""Next-Generation User Intelligence Engine for Rose PC Agent."""


def __getattr__(name: str):
    if name == "UserIntelligenceEngine":
        from intelligence.engine import UserIntelligenceEngine
        return UserIntelligenceEngine
    raise AttributeError(name)

