// Driver for SimplexNoise (https://github.com/SRombauts/SimplexNoise, MIT): prints 1D/2D/3D
// noise samples and fractal sums so the C++ and Mojo builds can be diffed.
#include <cstdio>
#include "SimplexNoise.h"

int main() {
    double sum1 = 0, sum2 = 0, sum3 = 0;
    for (int i = 0; i < 16; i++) {
        float x = i * 0.37f - 2.0f;
        float n1 = SimplexNoise::noise(x);
        float n2 = SimplexNoise::noise(x, x * 0.5f + 1.25f);
        float n3 = SimplexNoise::noise(x, 0.75f - x, x * 1.5f);
        printf("%2d % .6f % .6f % .6f\n", i, n1, n2, n3);
        sum1 += n1; sum2 += n2; sum3 += n3;
    }
    SimplexNoise fbm(0.5f, 2.0f, 2.0f, 0.5f);
    SimplexNoise dflt;
    for (int octaves = 1; octaves <= 5; octaves += 2) {
        printf("oct %d % .6f % .6f % .6f % .6f\n", octaves, fbm.fractal(octaves, 1.3f),
               fbm.fractal(octaves, 0.2f, 3.4f), fbm.fractal(octaves, 5.1f, -0.7f, 2.2f),
               dflt.fractal(octaves, 0.9f, 0.1f));
    }
    // a coarse ASCII height map
    const char* shades = " .:-=+*#%@";
    for (int y = 0; y < 12; y++) {
        for (int x = 0; x < 48; x++) {
            float v = fbm.fractal(4, x * 0.11f, y * 0.23f);
            int idx = (int)((v + 1.0f) * 4.99f);
            if (idx < 0) idx = 0;
            if (idx > 9) idx = 9;
            putchar(shades[idx]);
        }
        putchar('\n');
    }
    printf("sums % .6f % .6f % .6f\n", sum1, sum2, sum3);
    return 0;
}
