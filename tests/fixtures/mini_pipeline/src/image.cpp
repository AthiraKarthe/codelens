#include "image.h"
#include <fstream>
#include <stdexcept>

namespace cvlite {

Image ImageLoader::load(const std::string& path) {
    std::ifstream f(path, std::ios::binary);
    if (!f) {
        throw std::runtime_error("cannot open " + path);
    }
    Image img;
    f >> img.width >> img.height;
    img.pixels.resize(img.width * img.height);
    f.read(reinterpret_cast<char*>(img.pixels.data()), img.pixels.size());
    if (!validate(img)) {
        return Image{};
    }
    return img;
}

bool ImageLoader::validate(const Image& img) const {
    return img.width > 0 && img.height > 0 && !img.empty();
}

}  // namespace cvlite
