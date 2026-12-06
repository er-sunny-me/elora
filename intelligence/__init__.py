"""Next-Generation User Intelligence Engine for Rose PC Agent."""


def __getattr__(name: str):
    if name == "UserIntelligenceEngine":
        from intelligence.engine import UserIntelligenceEngine
        return UserIntelligenceEngine
    if name == "MultiAgentCoordinator":
        from intelligence.multi_agent import MultiAgentCoordinator
        return MultiAgentCoordinator
    raise AttributeError(name)

