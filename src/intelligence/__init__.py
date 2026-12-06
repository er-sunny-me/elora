"""Next-Generation User Intelligence Engine for Rose PC Agent."""


def __getattr__(name: str):
    if name == "UserIntelligenceEngine":
        from src.intelligence.engine import UserIntelligenceEngine
        return UserIntelligenceEngine
    if name == "MultiAgentCoordinator":
        from src.intelligence.multi_agent import MultiAgentCoordinator
        return MultiAgentCoordinator
    raise AttributeError(name)

