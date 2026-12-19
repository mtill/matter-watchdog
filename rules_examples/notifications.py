"""Reactions the JSON config could never express: your own conditions on events."""


def setup(w):
    door = w.sensor(12, "Front door")
    plug = w.plug(50)

    @w.on_open(door)
    async def door_opened(event):
        if event.snapshot:  # a state re-sync after a reconnect, not somebody opening the door
            return
        if w.between("22:00", "06:00"):
            await w.notify("Front door opened at night!")
            await w.buzz("ALARM")

    @w.on_change(plug, "power_w")
    async def washing_machine(change):
        """Plug power as a trigger: under 5 W after having been busy means the machine is done."""
        if change.old is not None and change.old > 100 and change.new < 5:
            await w.notify("Washing machine finished.")

    @w.every(3600)
    def hourly():
        w.log.info("Front door is %s.", "open" if door.is_open else "closed")
