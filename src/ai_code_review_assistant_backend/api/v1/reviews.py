from typing  import List,Any
from fastapi import APIRouter,Depends,status,HTTPException
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.api.v1.auth import get_current_user, verify_repo_access
from ai_code_review_assistant_backend.schemas.review import ReviewDetailResponse,ReviewCreateRequest,ReviewSummaryResponse
from ai_code_review_assistant_backend.db.session import get_db
from ai_code_review_assistant_backend.db.models import Repository,PRReview,User
from ai_code_review_assistant_backend.services.review_service import review_pull_request
from ai_code_review_assistant_backend.services.rag_service import build_ai_http_exception

router=APIRouter(tags=['PR Reviews'])
#1.POST /repositories/{repo_id}/review -Trigger a code review

@router.post(
  '/repositories/{repo_id}/review',
  response_model=ReviewDetailResponse,
  status_code=status.HTTP_201_CREATED
)
def trigger_pull_request_review(repo_id:int,request:ReviewCreateRequest,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  Submit a Git Diff to be audited by AI Review Assistant
  Evalutes BUG_RISK,SECURITY,MISSING_TESTS and Architecture
  Saves findings
  """
  verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)

  try:
    review_result=review_pull_request(
      repo_id=repo_id,
      diff_text=request.diff_text,
      db=db,
      pr_number=request.pr_number,
      commit_sha=request.commit_sha
    )
  except Exception as e:
      raise build_ai_http_exception(e, "Error executing PR review")

  # fetch the newly created record with its findings populated
  review_record=db.query(PRReview).filter(PRReview.id == review_result['review_id']).first()
  return review_record

#2.GET /repositories/{repo_id}/reviews - List all the past reviews for a repo
@router.get(
   '/repositories/{repo_id}/reviews',
   response_model=List[ReviewSummaryResponse]
)
def list_repository_reviews(repo_id:int,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
   """
   List all past pull requests reviews conducted for this repo
   """

   verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)

   results=db.query(PRReview).filter(PRReview.repo_id == repo_id).order_by(PRReview.created_at.desc()).all()
   return results

#3.GET /reviews/{review_id} -Get single review with all findings
@router.get('/reviews/{review_id}',response_model=ReviewDetailResponse)
def get_review_detail(review_id:int,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
   """
   Retrieve full details of specific review,including all flagged findings
   """

   review=db.query(PRReview).filter(PRReview.id == review_id).first()
   if not review:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Review with ID {review_id} not found"
        )
   verify_repo_access(repo_id=review.repo_id, current_user=current_user, db=db)
   return review
   