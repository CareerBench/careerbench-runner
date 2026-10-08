"""One synthetic conversation: a persona (the learner) talking to an advisor target.

``ConversationRunner`` owns the loop and persistence; ``PersonaAgent`` produces
the learner's side; the advisor's side is the target plugin's ``TargetSession``.
"""
