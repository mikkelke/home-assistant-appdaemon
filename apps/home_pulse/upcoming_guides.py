"""What to do for each maintenance task, step by step, for the sheet of its row on the dashboard's Now
timeline. The one place the text lives: the rows carry it as `steps` and `warn`, the dashboard only
shows it. Plain ASCII English, three to six steps and the safety note the manual stresses.

The Miele guides follow the operating instructions of the machines (Danish, the PDFs the distilled
docs in apps/appliances/docs cite): the dishwasher's Rengoring og vedligeholdelse pp. 63-69, the
washer's pp. 15, 37-41 and 45-46, the dryer's pp. 11 and 40-45. The washer's drum clean adds the
usual household care: the door seal, oxygen bleach rather than vinegar. The Rober2 guides are the
Roborock Q8 Max routine for each part. The xBloom Studio guides are the usual care of its parts,
provisional like their intervals until the xBloom manual is checked. The humidifier guides follow the
SwitchBot Evaporative Humidifier manual's Care and Maintenance section.
"""

from typing import NamedTuple


class Guide(NamedTuple):
    steps: tuple
    warn: str


GUIDES = {
    "humidifier:water": Guide(
        steps=(
            "Switch off and unplug the humidifier. Lift out the water tank.",
            "Empty it and rinse it with clean water.",
            "Refill with fresh water and put the tank back in place.",
        ),
        warn="Never tip the humidifier to empty it.",
    ),
    "humidifier:monthly": Guide(
        steps=(
            "Switch off and unplug. Remove the tank and the side prefilter, then slide out the water tray.",
            "Vacuum the prefilters or rinse them with clean water. Wipe the housing with a soft cloth.",
            "Empty and rinse the tray with clean water. Leave the float assembled.",
            "Take the wick out of its frame. Rinse the frame and wash the wick in clean or lukewarm water.",
            "Refit the wick while it is moist and reassemble. Repeat wick cleaning when the filter light comes on, "
            "after about 240 hours of use.",
            "After cleaning the wick, hold Reset for 3 seconds or reset its usage time in the SwitchBot app.",
        ),
        warn="Never tip the unit to empty it. Do not brush or tumble-dry the wick.",
    ),
    "dishwasher:hygiene": Guide(
        steps=(
            "Run the Intensive 75 C programme with a normal load of dishes. Heavily soiled pots and pans are ideal for it.",
            "It cleans the wash cabinet and stops germs and odour. Miele says to run it about once a month.",
            "Pick Intensive on the dishwasher card in the dashboard, during the run or after it, so the run is logged.",
        ),
        warn="The water is hot while it runs. Open the door with care.",
    ),
    "dishwasher:filters": Guide(
        steps=(
            "Switch the dishwasher off, take out the lower basket and lift off the lower spray arm (turn its collar "
            "anticlockwise).",
            "Pick out coarse food bits, then lift out the filter combination and pull the micro filter out of it.",
            "Rinse the filters under running water. Use a dish brush if needed.",
            "Middle arm: turn its collar clockwise. Upper arm: push it up and unscrew it anticlockwise (take the "
            "cutlery tray out first, if fitted).",
            "Poke food out of the arm nozzles with a pointed object, then rinse all the arms.",
            "Refit in reverse. Turn the lower arm's collar clockwise until its arrow meets the lock symbol. Check the "
            "arms spin freely.",
        ),
        warn="Never run the dishwasher without the filters and the lower spray arm.",
    ),
    "dishwasher:check": Guide(
        steps=(
            "Wipe the door seal with a damp cloth to remove food bits. The spray does not reach it, so mould can grow "
            "there.",
            "Wipe spilt food and drink off the sides of the door.",
            "Wipe the control panel with a damp cloth only.",
            "Clean the front with a clean sponge cloth, hand dish soap and warm water. Dry it with a soft cloth.",
            "Look the whole machine over for wear, damage or leaks.",
        ),
        warn="No scouring pads or powder, ammonia, acid, chloride, descaler, oven or glass cleaner, steel wool or "
             "steam cleaner: they damage the surfaces.",
    ),
    "washer:drum": Guide(
        steps=(
            "Pull the drawer out to the stop, press the lock button and lift it out. Scrub it and the softener "
            "channel in warm water.",
            "In the softener chamber (flower symbol) sits a small plastic cap, the siphon. Pull it up, rinse it and "
            "its pipe, push it back.",
            "Brush soap and limescale off the nozzles in the drawer slot (look up inside it) with a bottle brush. Put "
            "the drawer back.",
            "Fold back the rubber door seal and wipe hair, lint and black slime out of its folds with a cloth and dish "
            "soap. Dry it.",
            "Bottom flap: towel and roasting tin under it, unscrew the drain filter slowly and let the water out. "
            "Rinse off lint and coins. Screw it back tight.",
            "Run Bomuld 90 C with the drum empty and a scoop of powder or oxygen bleach in it. Pick Drum clean on the "
            "washer card. Leave door + drawer ajar after.",
        ),
        warn="Not vinegar or liquid detergent for this run: neither kills the slime, the bleach in powder does. The "
             "drain water is hot after a hot wash.",
    ),
    "washer:inlet": Guide(
        steps=(
            "Close the water tap and unscrew the inlet hose from it.",
            "Hose end: pull the rubber seal out, grab the plastic filter with pliers, pull it out and rinse it clean.",
            "Machine end: carefully unscrew the fluted plastic nut with pliers, pull out the second filter and rinse it.",
            "Refit both filters in reverse order. They must go back after cleaning.",
            "Screw the hose back onto the tap and open the tap.",
            "Check for drips at the connection. Tighten it more if water seeps out.",
        ),
        warn="Close the water tap before you start.",
    ),
    "dryer:plinth": Guide(
        steps=(
            "Open the plinth flap: press the round recess on it and it pops up.",
            "Take the handle and pull the plinth filter out. Pull the handle off the filter.",
            "Wash the filter under running water, pressing the water out now and then, until no residue shows.",
            "Wipe lint off the handle and the flap with a damp cloth. Do not damage the rubber seal.",
            "Drying slower? Also vacuum the opening above the door lint filters (long nozzle) and rinse the filters in "
            "warm water.",
            "Dry everything well. Push the plinth filter fully in and close the flap. Open and close the door while "
            "the dryer is on to reset the filter lamp.",
        ),
        warn="Unplug the dryer only after its cool-down is finished. Never run it without the plinth filter or with "
             "the flap open. Wet filters cause faults.",
    ),
    "coffee:rinse": Guide(
        steps=(
            "Wipe the shower screen under the brew head with a damp cloth.",
            "Lift off the cover over the scale, rinse it and wipe the scale plate dry.",
            "Let the parts dry before you put them back.",
        ),
        warn="Let the brew head cool down first.",
    ),
    "coffee:burrs": Guide(
        steps=(
            "Brew until the bean hopper is nearly empty, then switch the machine off and unplug it.",
            "Brush the grinder chute and the burrs with the small brush that came with the machine.",
            "Wipe the outlet above the dripper with a dry cloth.",
            "Plug in and grind a few grams of beans to clear the path before the next brew.",
        ),
        warn="Unplug the machine before you reach into the grinder. Never put water on the burrs.",
    ),
    "coffee:descale": Guide(
        steps=(
            "Dissolve the xBloom descaling powder in a full tank of water, as its pack says.",
            "Put a large jug under the brew head and run the descaling program from the xBloom app.",
            "Empty the jug, rinse the tank and fill it with clean water.",
            "Run the program again with the clean water to rinse the machine through.",
            "Rinse the dripper and the cover over the scale.",
        ),
        warn="Use a coffee machine descaler only, never vinegar. The water comes out hot.",
    ),
    "stick:filters": Guide(
        steps=(
            "Switch the stick vacuum off and empty the bin.",
            "Remove the pre-filter and the metal mesh/cyclone filter, then rinse them in water.",
            "Remove and wash the exhaust filter in water.",
            "Let every washed part dry for 24 h before refitting it.",
        ),
        warn="Never refit damp filters. No detergent and no dishwasher.",
    ),
    "stick:clogged": Guide(
        steps=(
            "Switch the stick vacuum off and detach the tube and nozzle.",
            "Look through the tube and nozzle for blockages and remove anything caught inside.",
            "Check the inlet to the bin for blockages, then refit the tube and nozzle.",
        ),
        warn="Switch the vacuum off before reaching into the air path.",
    ),
    "rober2:filter": Guide(
        steps=(
            "Switch the robot off and take out the dust bin.",
            "Pull the old filter out of the bin and put the new one in.",
            "Refit the dust bin.",
            "Switch the robot back on and put it on the dock.",
            "Tap Done here to reset the robot's filter counter.",
        ),
        warn="",
    ),
    "rober2:main_brush": Guide(
        steps=(
            "Switch the robot off and turn it upside down on a soft surface.",
            "Press the clips and lift off the main brush cover, then pull out the old brush.",
            "Fit the new brush and snap the cover back on.",
            "Switch the robot back on and put it on the dock.",
            "Tap Done here to reset the robot's main brush counter.",
        ),
        warn="",
    ),
    "rober2:side_brush": Guide(
        steps=(
            "Switch the robot off and turn it upside down on a soft surface.",
            "Pull the old side brush off (unscrew it if it is screwed on).",
            "Press the new brush on until it sits firm.",
            "Switch the robot back on and put it on the dock.",
            "Tap Done here to reset the robot's side brush counter.",
        ),
        warn="",
    ),
    "rober2:sensor": Guide(
        steps=(
            "Switch the robot off and take it off the dock.",
            "Wipe the cliff sensors on the underside and the wall sensor on the bumper with a soft dry cloth.",
            "Wipe the charging contacts on the robot and on the dock.",
            "Switch the robot back on and put it on the dock.",
            "Tap Cleaned here to reset the robot's sensor counter.",
        ),
        warn="",
    ),
}
