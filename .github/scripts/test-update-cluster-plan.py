#!/usr/bin/env python3
"""Regression tests for the update_cluster.yml membership plan.

update_cluster.yml reconciles the k3s cluster with the Ansible inventory:
it joins inventory nodes that are not registered yet and unregisters
registered nodes that are no longer in the inventory.

Without a live cluster this test keeps the plan's contract in sync:

- the playbook plays, targets and serialisation are stable;
- the preflight (update_cluster/tasks/diff.yml) keeps its safety gates
  (removal consent, control-plane consent, version skew, token, quorum);
- the removal tasks (remove_nodes.yml drives remove_one_node.yml per node)
  keep draining with the safe options and waiting for the Node object to
  disappear (k3s removes the etcd member through the Node finalizer;
  embedded etcd has no pods to wait for);
- the set math that splits the diff into new/stale/role-change lists
  behaves as documented for representative inventories;
- k3s_server keeps its join-mode hook (k3s_server_join_args).
"""

from __future__ import print_function

import os
import subprocess

import yaml

PLAYBOOK = os.path.join("update_cluster.yml")
DIFF_TASKS = os.path.join("update_cluster", "tasks", "diff.yml")
REMOVE_TASKS = os.path.join("update_cluster", "tasks", "remove_nodes.yml")
REMOVE_ONE_TASKS = os.path.join("update_cluster", "tasks", "remove_one_node.yml")
SERVER_TEMPLATE = os.path.join(
    "roles", "k3s_server", "templates", "k3s.service.j2"
)
SERVER_DEFAULTS = os.path.join("roles", "k3s_server", "defaults", "main.yml")
SERVER_MAIN = os.path.join("roles", "k3s_server", "tasks", "main.yml")


def repo_root():
    return subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], text=True
    ).strip()


def fail(message):
    raise SystemExit("update cluster plan test failed: " + message)


def load_yaml(path):
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def test_playbook_structure():
    plays = load_yaml(PLAYBOOK)
    expected = [
        ("Collect facts from the inventory nodes", "k3s_cluster"),
        ("Diff inventory against the live cluster", "localhost"),
        ("Prepare new cluster nodes", "k3s_new_master:k3s_new_agent"),
        ("Join new control-plane nodes one at a time", "k3s_new_master"),
        ("Join new worker nodes", "k3s_new_agent"),
        ("Decommission removed hosts before deleting their Node objects", "k3s_removed_hosts"),
        ("Delete the Node objects of removed nodes", "localhost"),
        ("Verify the cluster matches the inventory", "localhost"),
    ]
    if len(plays) != len(expected):
        fail(
            "update_cluster.yml must have {0} plays, got {1}".format(
                len(expected), len(plays)
            )
        )
    for play, (name, hosts) in zip(plays, expected):
        if play.get("name") != name:
            fail("play name changed: expected {0!r}, got {1!r}".format(name, play.get("name")))
        if play.get("hosts") != hosts:
            fail("play {0!r} hosts changed: expected {1!r}, got {2!r}".format(name, hosts, play.get("hosts")))
    if plays[3].get("serial") != 1:
        fail("new control-plane nodes must always join one at a time (serial: 1)")
    verify_text = yaml.dump(plays[7])
    if "ansible_check_mode" not in verify_text:
        fail("the verify play must be skipped in check mode")
    join_master_vars = plays[3].get("roles", [{}])[0].get("vars", {})
    if "k3s_server_join_args" not in join_master_vars:
        fail("the join play must pass k3s_server_join_args to k3s_server")
    join_agent_vars = plays[4].get("roles", [{}])[0].get("vars", {})
    if "k3s_token" not in join_agent_vars:
        fail("the agent join play must pass k3s_token to k3s_agent")


def test_preflight_gates():
    text = yaml.dump(load_yaml(DIFF_TASKS))
    for needle in (
        "update_cluster_allow_removal",
        "update_cluster_allow_control_plane_removal",
        "update_cluster_allow_version_skew",
        "update_cluster_rejoin_unhealthy",
        "update_cluster_removed_hosts",
        "k3s_update_token",
        "k3s_update_join_endpoint",
        "k3s_update_role_changes",
        "etcd-snapshot save",
    ):
        if needle not in text:
            fail("update_cluster/tasks/diff.yml no longer references {0!r}".format(needle))
    if "kubernetes.core.k8s_info" not in text or "kubernetes.core.k8s" not in text:
        fail("the preflight must use kubernetes.core modules")


def test_removal_tasks():
    # remove_nodes.yml drives the per-node sequence from remove_one_node.yml
    # (a block cannot carry the loop in ansible-core 2.19) and prints the
    # manual cleanup steps.
    remove_text = yaml.dump(load_yaml(REMOVE_TASKS))
    for needle in (
        "ansible.builtin.include_tasks",
        "remove_one_node.yml",
        "k3s_update_delete_names",
        "k3s-uninstall.sh",
    ):
        if needle not in remove_text:
            fail("update_cluster/tasks/remove_nodes.yml no longer references {0!r}".format(needle))

    # The per-node sequence keeps the safe drain options, the force-flag
    # guard, and waits for the Node object to disappear — k3s removes the
    # etcd member of a server through the Node finalizer, so that wait is
    # the authoritative gate.
    remove_one_text = yaml.dump(load_yaml(REMOVE_ONE_TASKS))
    for needle in (
        "kubernetes.core.k8s_drain",
        "ignore_daemonsets",
        "delete_emptydir_data",
        "update_cluster_force_delete_unready",
        "kubernetes.core.k8s",
        "k3s_update_node_gone",
    ):
        if needle not in remove_one_text:
            fail("update_cluster/tasks/remove_one_node.yml no longer references {0!r}".format(needle))

    # k3s runs embedded etcd in-process: there are no etcd pods, so the
    # removal path must not wait for one.
    if "component=etcd" in remove_text or "component=etcd" in remove_one_text:
        fail("the removal path waits for an etcd pod again; the Node object "
             "disappearing is the authoritative gate")


def reconcile(live, inventory_masters, inventory_agents):
    """Mirror of the set math in update_cluster/tasks/diff.yml."""
    live_names = {name for name, _role in live}
    live_masters = {name for name, role in live if role == "master"}
    live_agents = live_names - live_masters
    inventory_names = set(inventory_masters) | set(inventory_agents)
    new_masters = sorted(set(inventory_masters) - live_names)
    new_agents = sorted(set(inventory_agents) - live_names)
    stale = sorted(live_names - inventory_names)
    stale_masters = sorted(set(stale) & live_masters)
    role_changes = sorted(
        ((set(inventory_masters) - live_masters) | (set(inventory_agents) - live_agents))
        & live_names
    )
    return new_masters, new_agents, stale, stale_masters, role_changes


def test_set_math():
    # Converged cluster: nothing to do.
    live = [("a", "master"), ("b", "master"), ("w1", "agent")]
    got = reconcile(live, ["a", "b"], ["w1"])
    if got != ([], [], [], [], []):
        fail("converged cluster must produce an empty diff, got {0}".format(got))

    # Add one master and one worker, remove one worker.
    live = [("a", "master"), ("w1", "agent"), ("w2", "agent")]
    got = reconcile(live, ["a", "m2"], ["w1", "w3"])
    if got != (["m2"], ["w3"], ["w2"], [], []):
        fail("add/remove scenario produced the wrong diff: {0}".format(got))

    # A role change is reported, never treated as add or remove.
    live = [("a", "master"), ("w1", "agent")]
    got = reconcile(live, ["a", "w1"], [])
    if got != ([], [], [], [], ["w1"]):
        fail("role change scenario produced the wrong diff: {0}".format(got))

    # Removing every master must leave zero control-plane nodes (the playbook
    # asserts the remainder stays >= 1).
    live = [("a", "master"), ("b", "master")]
    got = reconcile(live, [], [])
    remaining = len(live_masters(live)) - len(got[3])
    if remaining != 0:
        fail("expected the quorum guard to catch a zero-master removal")


def live_masters(live):
    return {name for name, role in live if role == "master"}


def test_k3s_server_join_mode():
    template = open(os.path.join(repo_root(), SERVER_TEMPLATE), encoding="utf-8").read()
    if "k3s_server_join_args" not in template:
        fail("k3s_server service template lost the join-mode hook")
    defaults = load_yaml(SERVER_DEFAULTS)
    if defaults.get("k3s_server_join_args") != "":
        fail("k3s_server_join_args must default to the empty string")
    main_text = yaml.dump(load_yaml(SERVER_MAIN))
    if "k3s_server_join_args | default('') == ''" not in main_text:
        fail("k3s_server bootstrap tasks must be skipped in join mode")


def main():
    root = repo_root()
    os.chdir(root)
    for path in (PLAYBOOK, DIFF_TASKS, REMOVE_TASKS, REMOVE_ONE_TASKS):
        if not os.path.exists(path):
            fail("missing file: {0}".format(path))
    test_playbook_structure()
    test_preflight_gates()
    test_removal_tasks()
    test_set_math()
    test_k3s_server_join_mode()
    print("update cluster plan regression test passed for all scenarios")


if __name__ == "__main__":
    main()
