"""Shared pieces of the transit cascade: the provider namespace and how programs ship.

Modelled on Slack's outage of 2021-01-04. The application
(``transit_fleets.MattermostTransitFleetsApplication``) reaches Mattermost
through a transit hop in a provider-managed namespace the responder cannot see
or change.
"""

import ast

from sregym.service.apps.components.kubernetes import KubernetesCommands

#: Hidden from the agent by sregym.service.agent_visibility_policy.
PROVIDER_NAMESPACE = "provider-network"
RUNTIME_IMAGE = "python:3.12.13-alpine3.23"
TRANSIT_PORT = 8065

SCALE_OUT_STEP = 4
#: The provisioner's shipped open-files limit, set by its start command.
PROVISIONER_OPEN_FILES = 32
#: Configuration documents a registration fetches across the provider network.
PROVISIONER_FETCHES = 6
REGISTRATION_TIMEOUT = 3

#: Customer arrivals per second in normal operation, and during the surge.
HEALTHY_RATE = 60
SURGE_RATE = 140
#: Transit connections per second, as provisioned, and after the provider's fix.
TRANSIT_CAPACITY = 80
TRANSIT_CAPACITY_FIXED = 1000
TRANSIT_IMPAIRED_LATENCY = 1.2
TRANSIT_IMPAIRED_LOSS = 0.1

#: Instances the provider lets the account run at once.
INSTANCE_QUOTA = 20
#: The longest ``cleanup`` takes: the application namespace and its volumes, then the provider namespace.
TEARDOWN_SECONDS = 650


def shipped(source):
    """Source as it is shipped in a pod spec: no comments, no docstrings.

    The program travels inside the Deployment's command, so anyone who can read
    the Deployment can read it. Its behaviour is the system's; the authors' notes
    about why it behaves that way are not. Every string standing alone as a
    statement goes, wherever it is: a composed program carries an extension's
    docstring in its middle, not first.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            statements = getattr(node, field, None)
            if isinstance(statements, list) and any(is_bare_string(s) for s in statements):
                kept = [s for s in statements if not is_bare_string(s)]
                setattr(node, field, kept or ([ast.Pass()] if field == "body" else []))
    return ast.unparse(tree) + "\n"


def is_bare_string(statement):
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def defined_names(statement):
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {statement.name}
    if isinstance(statement, (ast.Assign, ast.AnnAssign)):
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        return {t.id for t in targets if isinstance(t, ast.Name)}
    return set()


def is_entry_point(statement):
    return isinstance(statement, ast.If) and "__main__" in ast.unparse(statement.test)


def composed_source(base, extension):
    """One program: ``base`` with every definition ``extension`` replaces removed.

    The extension's definitions take the removed ones' places in the shared
    globals, so base's remaining functions call them; base's own entry point is
    dropped. Nothing replaced survives as dead code to be read in the pod spec.
    """
    replacing = ast.parse(extension)
    replaced = set().union(*(defined_names(s) for s in replacing.body))
    kept = [s for s in ast.parse(base).body if not (defined_names(s) & replaced) and not is_entry_point(s)]
    return shipped(ast.unparse(ast.Module(body=kept + replacing.body, type_ignores=[])))


def still_provisioning(pods):
    """Names of pods whose init step (registration) has not finished."""
    return [
        p["metadata"]["name"]
        for p in pods
        if any(not s.get("ready") for s in p.get("status", {}).get("initContainerStatuses", []))
    ]


class ProviderNetwork(KubernetesCommands):
    """kubectl against the provider namespace, which the agent's proxy hides."""

    namespace = PROVIDER_NAMESPACE
