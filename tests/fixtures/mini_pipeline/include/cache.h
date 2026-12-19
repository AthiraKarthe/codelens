#pragma once
#include <map>
#include "image.h"

namespace cvlite {

class CVLITE_EXPORT FrameCache {
public:
    /// Returns the cached frame, loading it on a miss when `load_on_miss` is set.
    Image* get(int id, bool load_on_miss = false);
private:
    std::map<int, Image> frames_;
    ImageLoader loader_;
};

}  // namespace cvlite
