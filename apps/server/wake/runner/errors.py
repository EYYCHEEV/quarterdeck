from common import Refused


class UnresolvedManagement(Refused):
    def __init__(self, state):
        super().__init__("4xx")
        self.state = state if state in {"unstable", "unverified"} else "unverified"
