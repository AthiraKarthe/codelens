#include "cache.h"
#include <string>

namespace cvlite {

Image* FrameCache::get(int id, bool load_on_miss) {
    auto it = frames_.find(id);
    if (it != frames_.end()) return &it->second;
    if (!load_on_miss) return nullptr;
    frames_[id] = loader_.load("frame_" + std::to_string(id) + ".raw");
    return &frames_[id];
}

Image* warm(FrameCache& cache, int id) {
    return cache.get(id);
}

}  // namespace cvlite
