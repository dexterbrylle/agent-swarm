# Security

Report vulnerabilities privately through [GitHub private vulnerability reporting](https://github.com/dexterbrylle/agent-swarm/security): open the Security tab and select **Report a vulnerability**. Use synthetic data in reports; do not include secrets, private logs, or real customer data.

Replay and G3 run commands on the host as your user, without a sandbox. Review commands and evidence before running them, and use a trusted checkout.

The local `.agent-swarm/` directory can contain mission details and logs. Treat it as private and review it before sharing. To ignore it globally, add this line to your global Git ignore file:

```gitignore
.agent-swarm/
```
