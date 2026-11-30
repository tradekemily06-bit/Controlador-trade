from __future__ import annotations

import argparse
import json

from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
from security.postgres_tenant_membership import PostgresTenantMembershipStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Operator-only provisioning for OIDC tenant membership."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def scope(command_parser):
        command_parser.add_argument("--issuer", required=True)
        command_parser.add_argument("--tenant-id", required=True)
        command_parser.add_argument("--actor-subject", required=True)

    tenant = subparsers.add_parser("provision-tenant")
    scope(tenant)

    activate = subparsers.add_parser("activate-tenant")
    scope(activate)

    suspend = subparsers.add_parser("suspend-tenant")
    scope(suspend)

    add = subparsers.add_parser("add-member")
    scope(add)
    add.add_argument("--subject-id", required=True)
    add.add_argument("--roles", default="member")

    revoke = subparsers.add_parser("revoke-member")
    scope(revoke)
    revoke.add_argument("--subject-id", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    connection_factory = EnvironmentPostgresConnectionFactory.from_environment()
    store = PostgresTenantMembershipStore(connection_factory)
    store.initialize_schema()

    if args.command == "provision-tenant":
        changed = store.provision_tenant(
            args.issuer, args.tenant_id, actor_subject=args.actor_subject
        )
    elif args.command == "activate-tenant":
        changed = store.activate_tenant(
            args.issuer, args.tenant_id, actor_subject=args.actor_subject
        )
    elif args.command == "suspend-tenant":
        changed = store.suspend_tenant(
            args.issuer, args.tenant_id, actor_subject=args.actor_subject
        )
    elif args.command == "add-member":
        roles = [value.strip() for value in args.roles.split(",") if value.strip()]
        changed = store.add_member(
            args.issuer,
            args.tenant_id,
            args.subject_id,
            roles=roles,
            actor_subject=args.actor_subject,
        )
    elif args.command == "revoke-member":
        changed = store.revoke_member(
            args.issuer,
            args.tenant_id,
            args.subject_id,
            actor_subject=args.actor_subject,
        )
    else:
        raise ValueError("unsupported membership command")

    print(json.dumps({
        "command": args.command,
        "changed": bool(changed),
        "tenant_id": args.tenant_id,
        "subject_id": getattr(args, "subject_id", None),
        "execution_authorized": False,
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
