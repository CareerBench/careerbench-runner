"""Evals declared as a DAG of typed steps (eval.yml in the content repo).

``spec`` reads and checks the declaration, ``refs`` resolves references and conditions,
``steps`` holds the step types (llm, decision, python) and their registry, and ``executor``
runs a conversation through the steps and maps the outputs to a verdict.
"""
