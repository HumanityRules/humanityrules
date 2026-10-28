# Sandbox Cost per HA

_Last verified: October 28, 2026 · AWS `us-east-1`_

## Estimate

**$13.75 per HA per month** — gross AWS cost; excludes shared environment infrastructure, credits, tax, AWS Support, and model/API usage.

1. **Compute: $10.75** — one On-Demand `r8g.medium` at $0.05891/hour for 730 hours, divided across four configured 256 CPU / 1,792 MiB HA task slots.
2. **Block storage: $2.00** — one 100 GB runtime `gp3` volume per four-HA host.
3. **Secrets: $0.40** — one Secrets Manager secret per HA.
4. **Light usage: $0.60** — 1 GB of EFS storage, about 5.5 GB of NAT-processed traffic, and 0.1 GB of application logs per HA.

## Variable Costs

1. **Traffic** — $0.045 per NAT-processed GB; internet egress is free within the account's first 100 GB/month, then $0.09 per GB.
2. **Storage and logs** — $0.30 per EFS GB-month, $0.10 per ECR GB-month, and $0.50 per CloudWatch Logs ingested GB after the account free tier.
3. **Load and builds** — $0.008 per ALB capacity-unit hour and $0.08976 per running builder hour; the builder is normally stopped.
4. **Models and external APIs** — separate and dependent on provider, model, tokens, and customer activity.

Shared environment costs are excluded because they do not grow per HA. The sandbox shares the control plane's VPC, NAT gateway, application load balancer and public IPv4 addresses; builder storage, container images and DNS remain. Container Insights is disabled.
