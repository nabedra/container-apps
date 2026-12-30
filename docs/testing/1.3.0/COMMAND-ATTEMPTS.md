# Command and session checks

Before completing ordered output and background input, VBOX-002, VBOX-023
and PYBOX-001 have two attempts each. The guest implementer identified the
possibility of reordering between two pipes and partial input writes during
source review. No live checks have run on these records.
