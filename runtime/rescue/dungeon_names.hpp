#pragma once

#include <array>
#include <cstdint>
#include <string>
#include <string_view>

namespace skyrecomp::rescue {

/// Clean-room Explorers of Sky dungeon display names ordered by `enum dungeon_id` (0..179).
inline constexpr std::array<std::string_view, 180> kDungeonDisplayNames = {
    "Test Dungeon",            // 0
    "Beach Cave",              // 1
    "Beach Cave Pit",          // 2
    "Drenched Bluff",          // 3
    "Mt. Bristle",             // 4
    "Mt. Bristle Peak",        // 5
    "Waterfall Cave",          // 6
    "Apple Woods",             // 7
    "Craggy Coast",            // 8
    "Side Path",               // 9
    "Mt. Horn",                // 10
    "Rock Path",               // 11
    "Foggy Forest",            // 12
    "Forest Path",             // 13
    "Steam Cave",              // 14
    "Upper Steam Cave",        // 15
    "Steam Cave Peak",         // 16
    "Amp Plains",              // 17
    "Far Amp Plains",          // 18
    "Amp Clearing",            // 19
    "Northern Desert",         // 20
    "Quicksand Cave",          // 21
    "Quicksand Pit",           // 22
    "Underground Lake",        // 23
    "Crystal Cave",            // 24
    "Crystal Crossing",        // 25
    "Crystal Lake",            // 26
    "Chasm Cave",              // 27
    "Dark Hill",               // 28
    "Sealed Ruin",             // 29
    "Deep Sealed Ruin",        // 30
    "Sealed Ruin Pit",         // 31
    "Dusk Forest",             // 32
    "Deep Dusk Forest",        // 33
    "Treeshroud Forest",       // 34
    "Brine Cave",              // 35
    "Lower Brine Cave",        // 36
    "Brine Cave Pit",          // 37
    "Hidden Land",             // 38
    "Hidden Highland",         // 39
    "Old Ruins",               // 40
    "Temporal Tower",          // 41
    "Temporal Spire",          // 42
    "Temporal Pinnacle",       // 43
    "Mystifying Forest",       // 44
    "Mystifying Clearing",     // 45
    "Blizzard Island",         // 46
    "Crevice Cave",            // 47
    "Lower Crevice Cave",      // 48
    "Crevice Cave Pit",        // 49
    "Surrounded Sea",          // 50
    "Miracle Sea",             // 51
    "Deep Miracle Sea",        // 52
    "Miracle Seabed",          // 53
    "Ice Aegis Cave",          // 54
    "Regice Chamber",          // 55
    "Rock Aegis Cave",         // 56
    "Regirock Chamber",        // 57
    "Steel Aegis Cave",        // 58
    "Registeel Chamber",       // 59
    "Aegis Cave Pit",          // 60
    "Regigigas Chamber",       // 61
    "Mt. Travail",             // 62
    "The Nightmare",           // 63
    "Spacial Rift",            // 64
    "Deep Spacial Rift",       // 65
    "Spacial Rift Bottom",     // 66
    "Dark Crater",             // 67
    "Deep Dark Crater",        // 68
    "Dark Crater Pit",         // 69
    "Concealed Ruins",         // 70
    "Deep Concealed Ruins",    // 71
    "Marine Resort",           // 72
    "Bottomless Sea",          // 73
    "Bottomless Sea Depths",   // 74
    "Shimmer Desert",          // 75
    "Shimmer Desert Pit",      // 76
    "Mt. Avalanche",           // 77
    "Mt. Avalanche Peak",      // 78
    "Giant Volcano",           // 79
    "Giant Volcano Peak",      // 80
    "World Abyss",             // 81
    "World Abyss Pit",         // 82
    "Sky Stairway",            // 83
    "Sky Stairway Apex",       // 84
    "Mystery Jungle",          // 85
    "Deep Mystery Jungle",     // 86
    "Serenity River",          // 87
    "Landslide Cave",          // 88
    "Lush Prairie",            // 89
    "Tiny Meadow",             // 90
    "Labyrinth Cave",          // 91
    "Oran Forest",             // 92
    "Lake Afar",               // 93
    "Happy Outlook",           // 94
    "Mt. Mistral",             // 95
    "Shimmer Hill",            // 96
    "Lost Wilderness",         // 97
    "Midnight Forest",         // 98
    "Zero Isle North",         // 99
    "Zero Isle East",          // 100
    "Zero Isle West",          // 101
    "Zero Isle South",         // 102
    "Zero Isle Center",        // 103
    "Destiny Tower",           // 104
    "Dummy Dungeon",           // 105
    "Dummy Dungeon",           // 106
    "Oblivion Forest",         // 107
    "Treacherous Waters",      // 108
    "Southeastern Islands",    // 109
    "Inferno Cave",            // 110
    "1st Station Pass",        // 111
    "2nd Station Pass",        // 112
    "3rd Station Pass",        // 113
    "4th Station Pass",        // 114
    "5th Station Pass",        // 115
    "6th Station Pass",        // 116
    "7th Station Pass",        // 117
    "8th Station Pass",        // 118
    "9th Station Pass",        // 119
    "Sky Peak Summit Pass",    // 120
    "5th Station Clearing",    // 121
    "Sky Peak Summit",         // 122
    "Star Cave",               // 123
    "Deep Star Cave",          // 124
    "Star Cave (Rogue)",       // 125
    "Star Cave Depths",        // 126
    "Star Cave Pit",           // 127
    "Murky Forest",            // 128
    "Eastern Cave",            // 129
    "Fortune Ravine",          // 130
    "Fortune Ravine Depths",   // 131
    "Fortune Ravine Pit",      // 132
    "Barren Valley",           // 133
    "Deep Barren Valley",      // 134
    "Barren Valley Clearing",  // 135
    "Dark Wasteland",          // 136
    "Temporal Tower (SE5)",    // 137
    "Temporal Spire (SE5)",    // 138
    "Dusk Forest (SE5)",       // 139
    "Black Swamp",             // 140
    "Spacial Cliffs",          // 141
    "Dark Ice Mountain",       // 142
    "Dark Ice Mt. Peak",       // 143
    "Dark Ice Pinnacle",       // 144
    "Icicle Forest",           // 145
    "Vast Ice Mountain",       // 146
    "Vast Ice Mt. Peak",       // 147
    "Vast Ice Pinnacle",       // 148
    "Southern Jungle",         // 149
    "Boulder Quarry",          // 150
    "Deep Boulder Quarry",     // 151
    "Boulder Clearing",        // 152
    "Right Cave Path",         // 153
    "Left Cave Path",          // 154
    "Limestone Cavern",        // 155
    "Deep Limestone Cavern",   // 156
    "Limestone Depths",        // 157
    "Spring Cave",             // 158
    "Upper Spring Cave",       // 159
    "Upper Spring Cave",       // 160
    "Middle Spring Cave",      // 161
    "Lower Spring Cave",       // 162
    "Spring Cave Depths",      // 163
    "Spring Cave Pit",         // 164
    "Little Plains",           // 165
    "Mt. Clear",               // 166
    "Challenge River",         // 167
    "Trial Forest",            // 168
    "Guiding Sea",             // 169
    "Hidden Shopkeeper",       // 170
    "Dummy Dungeon",           // 171
    "Dummy Dungeon",           // 172
    "Dummy Dungeon",           // 173
    "Star Cave",               // 174
    "Shaymin Village",         // 175
    "Armaldo's Shelter",       // 176
    "Luminous Spring",         // 177
    "Hot Spring",              // 178
    "Friend Rescue",           // 179
};

[[nodiscard]] inline std::string DungeonDisplayName(uint8_t dungeon_id) {
    if (dungeon_id < kDungeonDisplayNames.size()) {
        const auto name = kDungeonDisplayNames[dungeon_id];
        if (name != "Dummy Dungeon" && name != "Test Dungeon") {
            return std::string(name);
        }
    }
    return "Dungeon #" + std::to_string(dungeon_id);
}

} // namespace skyrecomp::rescue
