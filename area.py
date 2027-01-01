"""
The area MSCLO covers, weather and aircraft: the lower 48 and at least 200 miles past every land border, into Canada and Mexico.

A box, in whole quarter degrees so it lines up with every grid used here (0.05, 0.1, 0.2 and the GFS model's 0.25 degree).
Checked against the coast and border lines: land within 200 miles of the lower 48 reaches 52.2 N, 23.1 N, 128.1 W and
63.0 W. The radar mosaic and the 3D clouds have their own, bigger box (20 to 55 N, 130 to 60 W). The aircraft
are asked for in one request for this box (adsb_forecaster.py).

If you change it, rebuild the ground elevation: tools/build_elevation.py.
"""
NORTH, SOUTH, WEST, EAST = 52.5, 22.5, -129.5, -62.5
MARGIN = 2.0        # airport reports are read from this far outside too, since they count for places up to 200 km away
STATIONS = (SOUTH - MARGIN, NORTH + MARGIN, WEST - MARGIN / 0.6, EAST + MARGIN / 0.6)       # south, north, west, east
OUTSIDE = "outside the area covered (the lower 48 and about 200 miles into Canada and Mexico)"


def inside(lat, lon):
    return SOUTH <= lat <= NORTH and WEST <= lon <= EAST
