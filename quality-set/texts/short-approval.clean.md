# Requirement: a human approves every proposal

1. A proposal SHALL be worked on only after one human has approved it. The author of a proposal cannot approve it, except that in a program whose list holds a single human, that human MAY approve their own proposal, and the record says so.
2. Both agents and humans may write proposals. The rule SHALL work for every program, including those with a single human.
3. An approval is recorded as the proposal's id, a hash of the approved text, the approver's name and the time. It is valid for that text only, until the proposal is closed.
4. The author may edit the text of a proposal at any time. The id stays the same; an edit ends any approval of the earlier text.
5. Agents SHALL NOT be able to approve. `tool approve <id>` asks an approval service for the decision. The service knows the approver by a second factor held on a device agents cannot reach, and refuses anyone who is not on the program's list of humans.
6. Agents run on the same machine, under the same system user, and can run any command of the tool. The approval service, the list of humans and the approval records belong to another system user, and agents cannot write them.
7. A proposal that waits for approval SHALL be shown in the console, oldest first. The human is reminded once, 3 days after it was filed.
8. A rejected proposal SHALL keep its text and the reason of the rejection.

Scenario: reminder. Given a proposal filed 30 hours ago and not decided, when the console is opened, then no reminder has been sent yet; it is sent 3 days after filing.

Scenario: unknown name. Given a person who is not on the list of humans, when they try to approve, then the service refuses and names the list.
