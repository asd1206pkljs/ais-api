from enum import Enum


class JobKind(str, Enum):
    TRAIN = "train"
    # A short simulator test run without a policy checkpoint (design doc 03 §10). Free of charge.
    VALIDATE = "validate"
