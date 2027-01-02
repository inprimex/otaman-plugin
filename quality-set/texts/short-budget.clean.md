# Requirement: daily spending limit for agent sessions

A program sets a daily budget in USD. The runner keeps sessions within it.

1. When a session ends, the runner SHALL add its cost to the total of the day.
2. A session SHALL NOT start while the total of the day is at or above the budget. A running session is never stopped.
3. One session runs at a time. A session SHALL NOT start while another is running.
4. The total of a day SHALL NOT exceed the budget by more than the cost of one session.
5. A day runs from 00:00 to 24:00 UTC. A session is counted on the day it ends.
6. At 00:00 UTC the runner SHALL write the finished day's total to the report. A written total SHALL NOT change.
7. Where the harness reports no cost, the cost SHALL be recorded as `unknown`, never as zero, and the session SHALL be counted in the total at the highest cost of one session that the program declares.
8. The human SHALL get one warning a day, when the total reaches 80% of the budget.

Scenario: warning. Given a budget of 100 USD and a total of 70 USD with no warning sent yet today, when a session that cost 12 USD ends, then the warning is sent; none follows that day.

Scenario: limit. Given a budget of 100 USD and a total of 100 USD, when an agent asks for a session, then it is refused and the message names the budget.
