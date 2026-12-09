#include "rescue_http_client.hpp"

#if defined(__APPLE__)
#import <Foundation/Foundation.h>

namespace skyrecomp::rescue {

HttpResponse PerformHttpRequest(const HttpRequest& request) {
    HttpResponse resp{};
    std::string url_err;
    if (!IsAllowedRescueUrl(request.url, &url_err)) {
        resp.error = std::move(url_err);
        return resp;
    }

    @autoreleasepool {
        NSString* urlStr = [NSString stringWithUTF8String:request.url.c_str()];
        NSURL* nsUrl = urlStr ? [NSURL URLWithString:urlStr] : nil;
        if (!nsUrl) {
            resp.error = "Invalid Rescue URL";
            return resp;
        }

        NSMutableURLRequest* nsReq = [NSMutableURLRequest requestWithURL:nsUrl];
        NSString* methodStr = [NSString stringWithUTF8String:request.method.c_str()];
        [nsReq setHTTPMethod:(methodStr ? methodStr : @"GET")];
        [nsReq setTimeoutInterval:static_cast<NSTimeInterval>(kHttpTotalTimeoutSeconds)];
        [nsReq setValue:@"application/json" forHTTPHeaderField:@"Accept"];
        [nsReq setValue:@"SkyRecompiled/1.0" forHTTPHeaderField:@"User-Agent"];

        if (!request.body.empty()) {
            NSString* ctStr = [NSString stringWithUTF8String:request.content_type.c_str()];
            [nsReq setValue:(ctStr ? ctStr : @"application/json") forHTTPHeaderField:@"Content-Type"];
            NSData* bodyData = [NSData dataWithBytes:request.body.data() length:request.body.size()];
            [nsReq setHTTPBody:bodyData];
        }

        NSURLSessionConfiguration* cfg = [NSURLSessionConfiguration ephemeralSessionConfiguration];
        cfg.timeoutIntervalForRequest = static_cast<NSTimeInterval>(kHttpConnectTimeoutSeconds);
        cfg.timeoutIntervalForResource = static_cast<NSTimeInterval>(kHttpTotalTimeoutSeconds);
        NSURLSession* session = [NSURLSession sessionWithConfiguration:cfg];

        __block NSData* resultData = nil;
        __block NSInteger statusCode = 0;
        __block NSString* errMsg = nil;
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);

        NSURLSessionDataTask* task = [session dataTaskWithRequest:nsReq
                                                completionHandler:^(NSData* data,
                                                                    NSURLResponse* urlResp,
                                                                    NSError* error) {
            if (error) {
                errMsg = [[error localizedDescription] copy];
            } else {
                if ([urlResp isKindOfClass:[NSHTTPURLResponse class]]) {
                    statusCode = [(NSHTTPURLResponse*)urlResp statusCode];
                }
                resultData = [data copy];
            }
            dispatch_semaphore_signal(sem);
        }];
        [task resume];

        const int64_t waitNs = static_cast<int64_t>(kHttpTotalTimeoutSeconds + 1) * NSEC_PER_SEC;
        if (dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, waitNs)) != 0) {
            [task cancel];
            [session invalidateAndCancel];
            resp.error = "Rescue HTTP request timed out";
            return resp;
        }

        [session finishTasksAndInvalidate];

        if (errMsg) {
            const char* utf8 = [errMsg UTF8String];
            resp.error = utf8 ? utf8 : "Network request failed";
        } else {
            resp.status_code = static_cast<int>(statusCode);
            if (resultData) {
                const NSUInteger len = [resultData length];
                if (len > kMaxHttpResponseBytes) {
                    resp.error = "Response exceeded 256 KiB limit";
                } else if (len > 0) {
                    resp.body.assign(static_cast<const char*>([resultData bytes]), len);
                }
            }
        }

#if !__has_feature(objc_arc)
        [errMsg release];
        [resultData release];
#endif
    }

    return resp;
}

} // namespace skyrecomp::rescue
#endif
