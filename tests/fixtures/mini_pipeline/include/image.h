#pragma once
#include <string>
#include <vector>

namespace cvlite {

struct Image {
    int width = 0;
    int height = 0;
    std::vector<unsigned char> pixels;

    bool empty() const { return pixels.empty(); }
};

/// Loads images from disk. Throws std::runtime_error if the file is missing.
class CVLITE_EXPORT ImageLoader {
public:
    /// Read a raw grayscale image (header: width height, then bytes).
    Image load(const std::string& path);
private:
    bool validate(const Image& img) const;
};

}  // namespace cvlite
