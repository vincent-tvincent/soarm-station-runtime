"""One jaw lock per gamepad trigger pickup. All openings are percentages."""


class GraspAttempt:
    # The encoder fallback requires an issued closing goal and sustained
    # immobility. Progress is relative to a fixed anchor, so small steps add up.
    DEMAND_GAP = 3.0
    PROGRESS = 0.5
    DWELL_S = 0.30
    MAX_SAMPLE_GAP_S = 0.10
    MAX_HOLD_BIAS = 2.0
    CLOSED_OPENING = 1.0

    def __init__(self, number):
        self.number = number
        self.held_opening = None
        self.reason = ''
        self.direction_reference = None
        self.opening = False
        self.peak_opening = 0.0
        self.next_status_read = 0.0
        self.last_tick = None
        self.last_full_close = None
        self.progress_at = None
        self.progress_opening = None
        self.progress_reason = None

    def pause_observation(self):
        self.progress_at = None
        self.last_tick = None
        self.last_full_close = None

    def _observe_plateau(self, now, measured, reason):
        if (self.progress_at is None or self.progress_reason != reason or
                abs(measured - self.progress_opening) >= self.PROGRESS):
            self.progress_at, self.progress_opening, self.progress_reason = now, measured, reason
        elif now - self.progress_at >= self.DWELL_S:
            self.reason = reason

    def update(self, now, requested, previous_goal, measured, read_overload):
        """Return a fixed hold setpoint after contact, or None while following."""
        if self.held_opening is not None:
            return self.held_opening

        if self.last_tick is None or now - self.last_tick > self.MAX_SAMPLE_GAP_S:
            self.pause_observation()
        self.last_tick = now
        # A pickup inside the settled-endpoint band cannot demonstrate a
        # closing stroke until both the jaw and its goal have opened past
        # it by the same margin used to distinguish motion from encoder noise.
        confirmed_opening = min(measured, previous_goal)
        if confirmed_opening > self.DEMAND_GAP + self.PROGRESS:
            self.peak_opening = max(self.peak_opening, confirmed_opening)
        if self.direction_reference is None:
            self.direction_reference = requested
        elif abs(requested - self.direction_reference) >= self.PROGRESS:
            self.opening = requested > self.direction_reference
            self.direction_reference = requested

        closing = not self.opening and self.peak_opening - requested >= self.PROGRESS
        previous_close = self.last_full_close
        self.last_full_close = requested if closing and requested <= 0.5 else None
        full_goal = self.last_full_close is not None and previous_goal <= requested + 0.1
        # A release may arrive on the same tick that the previous goal first
        # reaches the measured endpoint. Use only the immediately preceding
        # closing demand, and require the issued goal to have caught up to it.
        tight_goal = full_goal
        if previous_close is not None and requested > previous_close:
            tight_goal = previous_goal <= previous_close + 0.1
        if tight_goal and measured <= self.CLOSED_OPENING:
            self.reason = 'FULLY_CLOSED'
        elif not closing:
            self.progress_at = None
            return None
        else:
            demand_gap = measured - max(previous_goal, requested)
            if demand_gap >= self.PROGRESS and read_overload is not None and now >= self.next_status_read:
                overloaded = read_overload()
                self.next_status_read = now + (1.0 if overloaded is None else 0.1)
                if overloaded:
                    self.reason = 'SERVO_OVERLOAD'
            if not self.reason:
                if full_goal and self.CLOSED_OPENING < measured <= self.DEMAND_GAP:
                    self._observe_plateau(now, measured, 'FULLY_CLOSED')
                elif demand_gap >= self.DEMAND_GAP:
                    self._observe_plateau(now, measured, 'NO_JAW_PROGRESS')
                else:
                    self.progress_at = None

        if self.reason:
            # Back off excess position error while keeping a small amount of
            # already-applied squeeze. Never tighten past the last issued goal.
            self.held_opening = max(previous_goal, measured - self.MAX_HOLD_BIAS)
        return self.held_opening
