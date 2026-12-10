"""
Face Detection and Recognition Utilities for RollVision Attendance System
Uses OpenCV DNN SFace (State-of-the-Art) for high accuracy.
Improved: Better detection with CLAHE preprocessing, Haar cascade fallback,
          stricter match threshold, and robust error handling.
"""

import cv2
import numpy as np
import os
import json
import base64
import secrets
import time
import logging
from django.conf import settings

logger = logging.getLogger(__name__)

# ==================== Configuration ====================
# SFace uses Cosine Similarity. Score range: -1.0 to 1.0
# With raw BGR preprocessing (scalefactor=1.0), calibrated thresholds:
#   Same-person avg: ~0.40, Diff-person avg: ~0.26
#   Threshold set at midpoint 0.35 to accept matches while rejecting cross-person
FACE_MATCH_THRESHOLD = 0.35       # Min cosine similarity to accept a match
FACE_DETECTION_THRESHOLD = 0.50   # SSD DNN confidence (0.5 = 50% confidence required)
FACE_MIN_SIZE = (60, 60)          # Minimum face size in pixels (smaller for far-away faces)
ENABLE_PREPROCESSING = True       # Apply CLAHE + noise reduction before detection
ENABLE_QUALITY_CHECKS = True

class FaceDetectionError(Exception):
    """Custom exception for face detection errors"""
    pass

class FaceRecognizer:
    """Handle face detection and SFace recognition"""
    
    def __init__(self):
        self.known_face_encodings = []
        self.known_face_ids = []
        self._is_trained = False
        self.detection_model = "opencv_sface_2021"
        
        # Paths
        models_dir = os.path.join(settings.BASE_DIR, 'dashboard', 'models')
        
        # Detection Model (ResNet SSD) - High accuracy deep learning detector
        self.proto_path = os.path.join(models_dir, 'deploy.prototxt')
        self.model_path = os.path.join(models_dir, 'res10_300x300_ssd_iter_140000.caffemodel')
        
        # Recognition Model (SFace) - State-of-the-art face recognition
        self.sface_path = os.path.join(models_dir, 'face_recognition_sface_2021dec.onnx')
        
        # Load Primary DNN Networks
        self.detector = None
        self.recognizer = None
        self.haar_cascade = None
        
        try:
            self.detector = cv2.dnn.readNetFromCaffe(self.proto_path, self.model_path)
            self.recognizer = cv2.dnn.readNetFromONNX(self.sface_path)
            logger.info("OpenCV SFace Models loaded successfully.")
        except Exception as e:
            logger.error(f"Failed to load DNN models: {e}")
        
        # Load Haar Cascade as fallback detector
        try:
            haar_path = cv2.data.haarcascades + 'haarcascade_frontalface_default.xml'
            self.haar_cascade = cv2.CascadeClassifier(haar_path)
            if self.haar_cascade.empty():
                self.haar_cascade = None
                logger.warning("Haar cascade failed to load.")
            else:
                logger.info("Haar cascade loaded as fallback detector.")
        except Exception as e:
            logger.warning(f"Haar cascade not available: {e}")
            self.haar_cascade = None
            
        # Initialize Cache
        self.refresh_encodings()

    def refresh_encodings(self):
        """Load all valid SFace encodings from DB into memory.
        
        Only loads 'opencv_sface_v1' encoded faces. Old 'lbph_v1' 
        encodings are incompatible and must be re-registered.
        """
        try:
            from dashboard.models import FaceEncoding
            
            encodings = FaceEncoding.objects.filter(is_active=True).select_related('student')
            
            self.known_face_encodings = []
            self.known_face_ids = []
            
            count = 0
            skipped_incompatible = 0
            
            for enc in encodings:
                try:
                    data = json.loads(enc.encoding_data)
                    
                    if isinstance(data, dict):
                        version = data.get('version', '')
                        
                        if version == 'opencv_sface_v1':
                            encoding_list = data.get('encoding', [])
                            if len(encoding_list) > 0:
                                vec = np.array(encoding_list, dtype=np.float32)
                                # Ensure vector is normalized (unit length)
                                norm = np.linalg.norm(vec)
                                if norm > 0:
                                    vec = vec / norm
                                self.known_face_encodings.append(vec)
                                self.known_face_ids.append(enc.student.student_id)
                                count += 1
                            else:
                                logger.warning(f"Empty encoding for {enc.student.student_id} - needs re-registration")
                                skipped_incompatible += 1
                        else:
                            # lbph_v1 or other old formats - incompatible
                            logger.warning(
                                f"Incompatible encoding format '{version}' for student "
                                f"{enc.student.student_id} ({enc.student.name}). "
                                f"Student must re-register face."
                            )
                            skipped_incompatible += 1
                    else:
                        # Raw list format - old and incompatible
                        logger.warning(f"Raw list encoding (old format) for {enc.student.student_id} - needs re-registration")
                        skipped_incompatible += 1
                        
                except json.JSONDecodeError as e:
                    logger.error(f"JSON decode error for {enc.student.student_id}: {e}")
                except Exception as e:
                    logger.error(f"Failed to load encoding for {enc.student.student_id}: {e}")
            
            self._is_trained = (count > 0)
            
            if skipped_incompatible > 0:
                logger.warning(
                    f"Skipped {skipped_incompatible} incompatible/empty encodings. "
                    f"Affected students need to re-register their face."
                )
            
            logger.info(f"Loaded {count} SFace encodings into memory ({skipped_incompatible} skipped).")
            return True
            
        except Exception as e:
            logger.error(f"Error refreshing encodings: {e}")
            return False

    def preprocess_image(self, image):
        """
        Apply image enhancement for better face detection:
        - CLAHE histogram equalization for better contrast
        - Noise reduction
        Returns the enhanced image (still BGR)
        """
        if not ENABLE_PREPROCESSING:
            return image
            
        # Convert to LAB color space for CLAHE
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
        l_channel, a, b = cv2.split(lab)
        
        # Apply CLAHE to L channel (luminance)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        l_enhanced = clahe.apply(l_channel)
        
        # Merge back and convert to BGR
        lab_enhanced = cv2.merge([l_enhanced, a, b])
        enhanced = cv2.cvtColor(lab_enhanced, cv2.COLOR_LAB2BGR)
        
        # Light noise reduction while preserving edges
        enhanced = cv2.bilateralFilter(enhanced, 5, 30, 30)
        
        return enhanced
    
    def detect_faces(self, image, preprocess=True):
        """
        Detect faces using OpenCV DNN SSD with Haar cascade fallback.
        Returns list of (x, y, w, h)
        """
        if image is None or image.size == 0:
            return []
        
        # Preprocess for better detection
        if preprocess and ENABLE_PREPROCESSING:
            proc_image = self.preprocess_image(image)
        else:
            proc_image = image
            
        (h, w) = proc_image.shape[:2]
        
        faces = []
        
        # --- Primary: DNN SSD Detector ---
        if self.detector is not None:
            faces = self._detect_with_dnn(proc_image, w, h)
        
        # --- Fallback: Haar Cascade (if DNN finds nothing) ---
        if not faces and self.haar_cascade is not None:
            logger.info("DNN found no faces, trying Haar cascade fallback...")
            faces = self._detect_with_haar(proc_image)
        
        if not faces:
            logger.info(f"No faces detected in {w}x{h} image.")
        else:
            logger.info(f"Detected {len(faces)} face(s) in {w}x{h} image.")
                
        return faces
    
    def _detect_with_dnn(self, image, w, h):
        """Detect faces using OpenCV DNN (ResNet SSD)"""
        # Resize to 300x300 for SSD (use larger 600x600 for better detection at distance)
        input_size = 300
        blob = cv2.dnn.blobFromImage(
            cv2.resize(image, (input_size, input_size)), 
            scalefactor=1.0,
            size=(input_size, input_size), 
            mean=(104.0, 177.0, 123.0),
            swapRB=False
        )
            
        self.detector.setInput(blob)
        detections = self.detector.forward()
        
        faces = []
        max_conf = 0.0
        
        for i in range(0, detections.shape[2]):
            confidence = float(detections[0, 0, i, 2])
            if confidence > max_conf:
                max_conf = confidence
            
            if confidence > FACE_DETECTION_THRESHOLD:
                box = detections[0, 0, i, 3:7] * np.array([w, h, w, h])
                (startX, startY, endX, endY) = box.astype("int")
                
                # Clamp to image boundaries
                startX = max(0, int(startX))
                startY = max(0, int(startY))
                endX = min(w, int(endX))
                endY = min(h, int(endY))
                
                face_w = endX - startX
                face_h = endY - startY
                
                # Skip faces smaller than minimum size
                if face_w < FACE_MIN_SIZE[0] or face_h < FACE_MIN_SIZE[1]:
                    continue
                
                # Skip if face region is invalid
                if face_w <= 0 or face_h <= 0:
                    continue
                    
                faces.append((startX, startY, face_w, face_h))
                logger.debug(f"DNN face detected: conf={confidence:.3f}, rect=({startX},{startY},{face_w},{face_h})")
        
        if not faces:
            logger.debug(f"DNN: No faces above threshold {FACE_DETECTION_THRESHOLD}. Max conf: {max_conf:.3f}")
        
        return faces
    
    def _detect_with_haar(self, image):
        """Detect faces using Haar cascade (fallback)"""
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        # equalizeHist for better detection in poor lighting
        gray = cv2.equalizeHist(gray)
        
        # Multi-scale detection with good parameters
        detected = self.haar_cascade.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=5,
            minSize=FACE_MIN_SIZE,
            flags=cv2.CASCADE_SCALE_IMAGE
        )
        
        faces = []
        if len(detected) > 0:
            for (x, y, fw, fh) in detected:
                faces.append((int(x), int(y), int(fw), int(fh)))
                logger.debug(f"Haar face detected: rect=({x},{y},{fw},{fh})")
        
        return faces

    def encode_face(self, image, face_rect):
        """
        Generate 128d embedding using SFace.
        Applies padding and preprocessing for better quality.
        """
        if self.recognizer is None:
            return None
            
        (x, y, w, h) = face_rect
        (img_h, img_w) = image.shape[:2]
        
        # Add padding around face for better recognition context
        pad = int(max(w, h) * 0.15)
        x1 = max(0, x - pad)
        y1 = max(0, y - pad)
        x2 = min(img_w, x + w + pad)
        y2 = min(img_h, y + h + pad)
        
        face_roi = image[y1:y2, x1:x2]
        if face_roi.size == 0:
            logger.warning("Empty face ROI after crop")
            return None
        
        # Ensure minimum size for SFace
        if face_roi.shape[0] < 20 or face_roi.shape[1] < 20:
            logger.warning(f"Face ROI too small: {face_roi.shape}")
            return None
        
        # SFace ONNX model (face_recognition_sface_2021dec.onnx) in this build
        # handles normalization INTERNALLY. It expects raw BGR pixel values [0, 255].
        # Do NOT divide by 255 or apply mean subtraction - it collapses all embeddings.
        faceBlob = cv2.dnn.blobFromImage(
            face_roi,
            scalefactor=1.0,    # Raw BGR pixels - model normalizes internally
            size=(112, 112),
            mean=(0, 0, 0),
            swapRB=False        # Keep BGR - model was tested with BGR
        )
            
        self.recognizer.setInput(faceBlob)
        vec = self.recognizer.forward()
        vec = vec.flatten().astype(np.float32)
        
        # L2 normalize for cosine similarity (dot product)
        norm = np.linalg.norm(vec)
        if norm < 1e-8:
            logger.warning("Near-zero norm in face encoding")
            return None
        norm_vec = vec / norm
        
        return {
            'encoding': norm_vec.tolist(),
            'version': 'opencv_sface_v1'
        }

    def recognize_faces(self, image):
        """
        Recognize faces in image using SFace cosine similarity.
        Returns list of dicts with student_id, confidence, rect.
        """
        if image is None or image.size == 0:
            return []
        
        faces = self.detect_faces(image)
        results = []
        
        if not faces:
            return []
            
        if not self.known_face_encodings:
            logger.warning(
                "No face encodings in memory. Students may need to re-register. "
                "Call refresh_encodings() to reload from database."
            )
            return []
            
        known_encs = np.array(self.known_face_encodings, dtype=np.float32)  # Shape: (N, D)
            
        for (x, y, w, h) in faces:
            # Generate SFace embedding for this face
            encoding_data = self.encode_face(image, (x, y, w, h))
            if not encoding_data:
                logger.debug(f"Could not encode face at ({x},{y},{w},{h})")
                continue
                
            input_vec = np.array(encoding_data['encoding'], dtype=np.float32)  # Shape: (D,)
            
            # Cosine similarity: since both vectors are L2-normalized, dot product = cosine similarity
            scores = np.dot(known_encs, input_vec)  # Shape: (N,)
            
            best_idx = int(np.argmax(scores))
            max_score = float(scores[best_idx])
            
            student_id = None
            confidence = 0.0
            
            logger.debug(
                f"Face at ({x},{y},{w},{h}): best_score={max_score:.4f}, "
                f"threshold={FACE_MATCH_THRESHOLD}, "
                f"best_match={self.known_face_ids[best_idx]}"
            )
            
            if max_score >= FACE_MATCH_THRESHOLD:
                student_id = self.known_face_ids[best_idx]
                # Scale: threshold -> 50%, 1.0 -> 100%
                norm_score = (max_score - FACE_MATCH_THRESHOLD) / (1.0 - FACE_MATCH_THRESHOLD)
                confidence = 50.0 + (norm_score * 50.0)
                confidence = round(min(100.0, max(50.0, confidence)), 1)
                logger.info(
                    f"MATCH: student={student_id}, score={max_score:.4f}, "
                    f"confidence={confidence}%"
                )
            else:
                # Not recognized - show what percentage of threshold was reached
                if FACE_MATCH_THRESHOLD > 0:
                    confidence = round((max_score / FACE_MATCH_THRESHOLD) * 50.0, 1)
                confidence = max(0.0, confidence)
                logger.debug(f"NO MATCH: best_score={max_score:.4f} < threshold={FACE_MATCH_THRESHOLD}")
            
            results.append({
                'rect': (int(x), int(y), int(w), int(h)),
                'student_id': student_id,
                'confidence': confidence,
                'score': round(max_score, 4),
                'distance': round(1.0 - max_score, 4)  # for backward compat
            })
            
        return results

    def verify_face_quality(self, image, allow_multiple=False):
        """Verify image has detectable face(s) of acceptable quality."""
        if image is None or image.size == 0:
            return False, "Invalid or empty image", []
        
        faces = self.detect_faces(image)
        
        if len(faces) == 0:
            return False, "No face detected. Ensure good lighting and face the camera directly.", []
        
        if len(faces) > 1 and not allow_multiple:
            return False, f"Multiple faces detected ({len(faces)}). Only one person per registration.", []
        
        # Check face size quality
        for (x, y, w, h) in faces:
            if w < 80 or h < 80:
                return False, "Face too small or too far from camera. Move closer.", faces
        
        return True, "OK", faces

    def save_face_image(self, image, student_id, face_rect):
        x, y, w, h = face_rect
        face_dir = os.path.join(settings.MEDIA_ROOT, 'faces', f'student_{student_id}')
        os.makedirs(face_dir, exist_ok=True)
        filename = f"face_{secrets.token_hex(8)}.jpg"
        filepath = os.path.join(face_dir, filename)
        
        # Add padding
        pad_h = int(h * 0.2)
        pad_w = int(w * 0.2)
        h_img, w_img = image.shape[:2]
        y1 = max(0, y - pad_h); y2 = min(h_img, y + h + pad_h)
        x1 = max(0, x - pad_w); x2 = min(w_img, x + w + pad_w)
        
        cv2.imwrite(filepath, image[y1:y2, x1:x2])
        return os.path.join('faces', f'student_{student_id}', filename)

    @staticmethod
    def base64_to_image(base64_string):
        if ',' in base64_string:
            base64_string = base64_string.split(',')[1]
        img_data = base64.b64decode(base64_string)
        nparr = np.frombuffer(img_data, np.uint8)
        return cv2.imdecode(nparr, cv2.IMREAD_COLOR)

# Global Instance
face_recognizer = FaceRecognizer()
