# Short post

Same model, different job limits. At 8 jobs per run, project memory scored 11 vs 13. At 24, it scored 24 vs 16 and used 43% more solver time. On ketene alone it won all four high-limit pairs with less total solver time. Two molecules, fixed order. Worth replicating.

# Longer post

How much does a scientific agent gain from a lab’s procedures when both versions of the agent get the same job allowance?

We ran DeepSeek V4 Flash 32 times on two molecules. Each run targeted seven excitation energies. At eight jobs, neither arm got a single ketene state right. The agent with memory finished two states behind overall.

At 24 jobs, the same agent won six pairs and tied two. It got eight more states right. Six of those gains came from ketene, where the agent with memory used 45 jobs against 50 and took 634 fewer solver seconds in total.

Thioacetone was a different story. The agent gained two states at nearly double the solver time. Across both molecules, solver time rose 43%.

Only the higher allowance passed our development screen. We ran that batch second, so a randomized replication is the next test.

# Image description

Two pairs of bars compare correct predictions out of 56. At eight jobs, the score falls from 13 to 11 with project memory. At 24 jobs, it rises from 16 to 24.
