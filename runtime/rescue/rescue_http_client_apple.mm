#include "rescue_http_client.hpp"

#if defined(__APPLE__)
#import <Foundation/Foundation.h>

@interface SkyRescueSessionDelegate : NSObject <NSURLSessionDataDelegate>
@property(nonatomic, assign) NSInteger statusCode;
@property(nonatomic, strong) NSMutableData* buffer;
@property(nonatomic, copy) NSString* errorMessage;
@property(nonatomic, assign) BOOL exceededLimit;
@property(nonatomic, assign) dispatch_semaphore_t semaphore;
@end

@implementation SkyRescueSessionDelegate

- (instancetype)initWithSemaphore:(dispatch_semaphore_t)sem {
    self = [super init];
    if (self) {
        _statusCode = 0;
        _buffer = [[NSMutableData alloc] init];
        _errorMessage = nil;
        _exceededLimit = NO;
        _semaphore = sem;
    }
    return self;
}

#if !__has_feature(objc_arc)
- (void)dealloc {
    [_buffer release];
    [_errorMessage release];
    [super dealloc];
}
#endif

- (void)URLSession:(NSURLSession*)session
          dataTask:(NSURLSessionDataTask*)dataTask
didReceiveResponse:(NSURLResponse*)response
 completionHandler:(void (^)(NSURLSessionResponseDisposition))completionHandler {
    (void)session;
    if ([response isKindOfClass:[NSHTTPURLResponse class]]) {
        self.statusCode = [(NSHTTPURLResponse*)response statusCode];
    }
    const long long expected = [response expectedContentLength];
    if (expected > 0 && static_cast<size_t>(expected) > skyrecomp::rescue::kMaxHttpResponseBytes) {
        self.exceededLimit = YES;
        completionHandler(NSURLSessionResponseCancel);
        return;
    }
    completionHandler(NSURLSessionResponseAllow);
}

- (void)URLSession:(NSURLSession*)session
          dataTask:(NSURLSessionDataTask*)dataTask
    didReceiveData:(NSData*)data {
    (void)session;
    if (self.exceededLimit) {
        [dataTask cancel];
        return;
    }
    const NSUInteger incoming = [data length];
    if ([self.buffer length] + incoming > skyrecomp::rescue::kMaxHttpResponseBytes) {
        self.exceededLimit = YES;
        [dataTask cancel];
        return;
    }
    [self.buffer appendData:data];
}

- (void)URLSession:(NSURLSession*)session
              task:(NSURLSessionTask*)task
didCompleteWithError:(NSError*)error {
    (void)session;
    (void)task;
    if (error && !self.exceededLimit) {
        self.errorMessage = [error localizedDescription];
    }
    if (self.semaphore) {
        dispatch_semaphore_signal(self.semaphore);
    }
}

@end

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

        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        SkyRescueSessionDelegate* delegate = [[SkyRescueSessionDelegate alloc] initWithSemaphore:sem];
        NSURLSessionConfiguration* cfg = [NSURLSessionConfiguration ephemeralSessionConfiguration];
        cfg.timeoutIntervalForRequest = static_cast<NSTimeInterval>(kHttpConnectTimeoutSeconds);
        cfg.timeoutIntervalForResource = static_cast<NSTimeInterval>(kHttpTotalTimeoutSeconds);
        NSURLSession* session = [NSURLSession sessionWithConfiguration:cfg
                                                              delegate:delegate
                                                         delegateQueue:nil];

        NSURLSessionDataTask* task = [session dataTaskWithRequest:nsReq];
        [task resume];

        const int64_t waitNs = static_cast<int64_t>(kHttpTotalTimeoutSeconds + 1) * NSEC_PER_SEC;
        if (dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, waitNs)) != 0) {
            [task cancel];
            [session invalidateAndCancel];
#if !__has_feature(objc_arc)
            [delegate release];
#endif
            resp.error = "Rescue HTTP request timed out";
            return resp;
        }

        [session finishTasksAndInvalidate];

        if (delegate.exceededLimit) {
            resp.error = "Response exceeded 256 KiB limit";
        } else if (delegate.errorMessage) {
            const char* utf8 = [delegate.errorMessage UTF8String];
            resp.error = utf8 ? utf8 : "Network request failed";
        } else {
            resp.status_code = static_cast<int>(delegate.statusCode);
            const NSUInteger len = [delegate.buffer length];
            if (len > 0) {
                resp.body.assign(static_cast<const char*>([delegate.buffer bytes]), len);
            }
        }

#if !__has_feature(objc_arc)
        [delegate release];
#endif
    }

    return resp;
}

} // namespace skyrecomp::rescue
#endif
