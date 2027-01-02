# Requirement: a human approves every proposal

1. A proposal SHALL be worked on only after one human has approved it. The author of a proposal cannot approve it.
2. Both agents and humans may write proposals. The rule SHALL work for every program, including those with a single human.
3. An approval is recorded as the proposal's id, the approver's name and the time. It is valid until the proposal is closed.
4. The author may edit the text of a proposal at any time. The id stays the same.
5. Agents SHALL NOT be able to approve. The command `tool approve <id>` takes the approver's name from the environment variable `TOOL_HUMAN` and refuses a name that is not on the program's list of humans.
6. Agents run on the same machine, under the same system user, and can run any command of the tool.
7. A proposal that waits for approval SHALL be shown in the console, oldest first. The human is reminded once, 24 hours after it was filed.
8. A rejected proposal SHALL keep its text and the reason of the rejection.

Scenario: reminder. Given a proposal filed 30 hours ago and not decided, when the console is opened, then no reminder has been sent yet; it is sent 3 days after filing.

Scenario: unknown name. Given `TOOL_HUMAN=somebody` and no such human in the list, when `tool approve` is run, then it refuses and names the list.
