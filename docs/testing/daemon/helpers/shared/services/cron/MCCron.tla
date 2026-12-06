------------------------------ MODULE MCCron ------------------------------
EXTENDS Cron, TLC
CONSTANTS m1,m2,m3
MCNodes == {m1,m2,m3}
MCSymmetry == Permutations(MCNodes)
=============================================================================
